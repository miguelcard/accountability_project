from unittest.mock import patch

from django.test import TestCase, override_settings
from django.urls import reverse
from rest_framework.test import APIClient

from Models.habits.models import RecurrentHabit
from Models.reports.models import Report
from Models.spaces.models import Space, SpaceRole
from Models.users.account_deletion import delete_account
from Models.users.models import User

SEND_EMAIL = 'Models.reports.services.send_report_notification_email'
DELETE_FIREBASE = 'Models.users.account_deletion.firebase_auth.delete_user'


def make_user(username, **fields):
    return User.objects.create(username=username, email=f'{username}@test.com', firebase_uid=f'uid_{username}', **fields)


def client_for(user):
    client = APIClient()
    client.force_authenticate(user=user)
    return client


class ReportTestCase(TestCase):

    def setUp(self):
        self.author = make_user('rep_author', name='Rude', about='rude about')
        self.reporter = make_user('rep_reporter')
        self.outsider = make_user('rep_outsider')
        self.space = Space.objects.create(creator=self.author, name='Rude space', description='rude description')
        SpaceRole.objects.create(member=self.author, space=self.space, role='admin')
        SpaceRole.objects.create(member=self.reporter, space=self.space, role='member')
        self.habit = RecurrentHabit.objects.create(owner=self.author, title='Rude habit', times=1, time_frame='W')
        self.habit.spaces.add(self.space)

    def report(self, target_type, target, user=None, **extra):
        body = {'target_type': target_type, 'target_id': target.id, 'reason': 'harassment', **extra}
        return client_for(user or self.reporter).post(reverse('report-create'), body, format='json')


class CreateReportTests(ReportTestCase):

    def test_a_member_can_report_another_member(self):
        response = self.report('user', self.author, details='said something')

        self.assertEqual(response.status_code, 201)
        report = Report.objects.get()
        self.assertEqual(report.reporter, self.reporter)
        self.assertEqual(report.reported_user, self.author)
        self.assertEqual(report.space, self.space)
        self.assertEqual(report.details, 'said something')
        self.assertEqual(report.status, 'open')
        self.assertEqual(report.reported_text, 'username: rep_author\nname: Rude\nabout: rude about')

    def test_a_member_can_report_the_space_and_a_habit_in_it(self):
        self.assertEqual(self.report('space', self.space).status_code, 201)
        self.assertEqual(self.report('habit', self.habit).status_code, 201)

        space_report = Report.objects.get(target_type='space')
        self.assertIsNone(space_report.reported_user)
        self.assertEqual(space_report.reported_text, 'name: Rude space\ndescription: rude description')
        habit_report = Report.objects.get(target_type='habit')
        self.assertEqual(habit_report.reported_user, self.author)
        self.assertEqual(habit_report.reported_text, 'title: Rude habit\ndescription: ')

    def test_what_cannot_be_seen_cannot_be_reported(self):
        for target_type, target in (('user', self.author), ('space', self.space), ('habit', self.habit)):
            with self.subTest(target_type=target_type):
                self.assertEqual(self.report(target_type, target, user=self.outsider).status_code, 404)
        self.assertFalse(Report.objects.exists())

    def test_nobody_can_report_themselves_or_their_own_habit(self):
        self.assertEqual(self.report('user', self.author, user=self.author).status_code, 400)
        self.assertEqual(self.report('habit', self.habit, user=self.author).status_code, 400)
        self.assertFalse(Report.objects.exists())

    def test_invalid_input_is_refused(self):
        self.assertEqual(self.report('user', self.author, reason='because').status_code, 400)
        self.assertEqual(self.report('checkmark', self.author).status_code, 400)
        self.assertEqual(self.report('user', self.author, details='x' * 501).status_code, 400)
        self.assertFalse(Report.objects.exists())

    def test_signing_in_is_required(self):
        response = APIClient().post(reverse('report-create'), {}, format='json')

        self.assertIn(response.status_code, (401, 403))

    def test_reports_are_rate_limited(self):
        statuses = [self.report('space', self.space).status_code for _ in range(21)]

        self.assertEqual(statuses, [201] * 20 + [429])

    @patch(DELETE_FIREBASE)
    def test_a_report_stays_when_the_accounts_are_deleted(self, _delete):
        self.report('user', self.author)

        delete_account(self.author)
        delete_account(self.reporter)

        report = Report.objects.get()
        self.assertIsNone(report.reported_user)
        self.assertIsNone(report.reporter)
        self.assertIn('rep_author', report.reported_text)


class ReportNotificationTests(ReportTestCase):

    def _report(self):
        with self.captureOnCommitCallbacks(execute=True):
            return self.report('user', self.author, details='private words')

    @override_settings(REPORT_NOTIFICATION_EMAIL='moderator@test.com')
    @patch(SEND_EMAIL)
    def test_the_operator_is_emailed_without_user_written_text(self, send):
        self._report()

        send.assert_called_once_with('moderator@test.com', Report.objects.get().id, 'User', 'Harassment or bullying')

    @override_settings(REPORT_NOTIFICATION_EMAIL='')
    @patch(SEND_EMAIL)
    def test_no_email_is_sent_when_no_address_is_configured(self, send):
        self._report()

        send.assert_not_called()

    @override_settings(REPORT_NOTIFICATION_EMAIL='moderator@test.com')
    @patch(SEND_EMAIL, side_effect=RuntimeError('mail is down'))
    def test_a_failing_email_does_not_lose_the_report(self, _send):
        response = self._report()

        self.assertEqual(response.status_code, 201)
        self.assertTrue(Report.objects.exists())
