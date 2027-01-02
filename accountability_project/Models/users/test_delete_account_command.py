from io import StringIO
from unittest.mock import Mock, patch

from django.core.management import CommandError, call_command
from django.test import TestCase
from firebase_admin import auth as firebase_auth
from firebase_admin.exceptions import UnknownError

from Models.spaces.models import PendingInvite, Space
from Models.users.models import User
from Models.users.test_account_deletion import DELETE_FIREBASE, make_space, make_user

FIND_BY_EMAIL = 'Models.users.management.commands.delete_account.firebase_auth.get_user_by_email'


def run(*args):
    out = StringIO()
    call_command('delete_account', *args, stdout=out)
    return out.getvalue()


@patch(DELETE_FIREBASE)
class DeleteAccountCommandTests(TestCase):
    def setUp(self):
        self.user = make_user('leaver')
        self.space = make_space(self.user)

    def test_is_a_dry_run_by_default(self, delete_firebase):
        output = run('leaver')

        self.assertIn('Dry run', output)
        self.assertIn('1 with no other member', output)
        self.assertTrue(User.objects.filter(pk=self.user.pk).exists())
        self.assertTrue(Space.objects.filter(pk=self.space.pk).exists())
        delete_firebase.assert_not_called()

    def test_deletes_by_username_or_email_ignoring_case(self, delete_firebase):
        for identifier in ('LEAVER', 'Leaver@Test.com'):
            with self.subTest(identifier=identifier):
                delete_firebase.reset_mock()
                user = User.objects.filter(username='leaver').first() or make_user('leaver')

                run(identifier, '--delete')

                self.assertFalse(User.objects.filter(pk=user.pk).exists())
                delete_firebase.assert_called_once_with('uid_leaver')
        self.assertFalse(Space.objects.filter(pk=self.space.pk).exists())

    def test_changes_nothing_when_firebase_fails(self, delete_firebase):
        delete_firebase.side_effect = UnknownError('boom')

        with self.assertRaisesMessage(CommandError, 'nothing was changed'):
            run('leaver', '--delete')

        self.assertTrue(User.objects.filter(pk=self.user.pk).exists())
        self.assertTrue(Space.objects.filter(pk=self.space.pk).exists())

    def test_deletes_a_firebase_account_that_never_chose_a_username(self, delete_firebase):
        PendingInvite.objects.create(email='guest@test.com', space=self.space, invited_by=self.user)

        with patch(FIND_BY_EMAIL, return_value=Mock(uid='uid_guest')):
            run('guest@test.com', '--delete')

        delete_firebase.assert_called_once_with('uid_guest')
        self.assertFalse(PendingInvite.objects.filter(email='guest@test.com').exists())
        self.assertTrue(User.objects.filter(pk=self.user.pk).exists())

    def test_reports_when_there_is_nothing_to_delete(self, delete_firebase):
        with patch(FIND_BY_EMAIL, side_effect=firebase_auth.UserNotFoundError('no such user')):
            for identifier in ('nobody', 'nobody@test.com'):
                with self.subTest(identifier=identifier), self.assertRaises(CommandError):
                    run(identifier, '--delete')

        delete_firebase.assert_not_called()
