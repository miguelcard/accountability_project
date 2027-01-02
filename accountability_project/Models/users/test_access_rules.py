"""
What a signed-in stranger (anyone can become one, as a guest) or an ordinary member must not be able to do.
"""
import json
from datetime import date
from unittest.mock import patch

from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse
from rest_framework.test import APIClient

from Models.habits.models import CheckMark, RecurrentHabit
from Models.spaces.models import PendingInvite, Space, SpaceRole
from Models.users.models import User


def make_user(username):
    return User.objects.create(username=username, email=f'{username}@test.com', firebase_uid=f'uid_{username}')


def make_space(owner, name):
    space = Space.objects.create(creator=owner, name=name)
    SpaceRole.objects.create(member=owner, space=space, role='admin')
    return space


def make_habit(owner, title, space=None):
    habit = RecurrentHabit.objects.create(owner=owner, title=title, times=1, time_frame='W')
    if space:
        habit.spaces.add(space)
    return habit


def client_for(user):
    client = APIClient()
    client.force_authenticate(user=user)
    return client


class AccessTestCase(TestCase):

    def setUp(self):
        cache.clear()
        self.owner = make_user('acc_owner')
        self.member = make_user('acc_member')
        self.outsider = make_user('acc_outsider')
        self.space = make_space(self.owner, 'Private space name')
        self.role = SpaceRole.objects.create(member=self.member, space=self.space, role='member')
        self.habit = make_habit(self.owner, 'Private habit title', self.space)


class NothingOfOthersInHtmlTests(AccessTestCase):
    """An HTML rendering of an endpoint comes with forms, whose dropdowns list whatever a field accepts."""

    def ask_for_html(self, path, body):
        response = client_for(self.outsider).generic(
            'GET', path, data=json.dumps(body), content_type='application/json', HTTP_ACCEPT='text/html'
        )
        return response.content.decode()

    def test_no_habit_titles(self):
        own = make_habit(self.outsider, 'Mine')
        checkmark = CheckMark.objects.create(habit=own, date=date.today(), status='DONE')

        page = self.ask_for_html(
            f'/api/v1/habits/recurrent/{own.id}/checkmarks/{checkmark.id}', {'date': str(date.today()), 'habit': own.id}
        )

        self.assertNotIn('Private habit title', page)

    def test_no_space_names(self):
        own = make_habit(self.outsider, 'Mine')

        page = self.ask_for_html(f'/api/v1/habits/recurrent/{own.id}', {'title': 'x', 'times': 1, 'time_frame': 'W'})

        self.assertNotIn('Private space name', page)


class HabitInputTests(AccessTestCase):

    def test_a_frequency_outside_what_the_app_offers_is_refused(self):
        url = reverse('recurrent-detail', args=[self.habit.id])

        for body in ({'times': 0}, {'times': -3}, {'times': 8}, {'time_frame': 'X'}):
            with self.subTest(body=body):
                self.assertEqual(client_for(self.owner).patch(url, body, format='json').status_code, 400)
        response = client_for(self.owner).post(
            reverse('recurrent'), {'title': 'x', 'times': 0, 'time_frame': 'W', 'spaces': [self.space.id]}, format='json'
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            client_for(self.owner).patch(url, {'times': 31, 'time_frame': 'M'}, format='json').status_code, 200
        )

    def test_a_bad_frequency_already_stored_does_not_break_the_space_for_others(self):
        RecurrentHabit.objects.filter(pk=self.habit.pk).update(times=0)
        self.habit.config_history.update(times=0)

        response = client_for(self.member).get(reverse('spaces-habits-list', args=[self.space.id]))

        self.assertEqual(response.status_code, 200)

    def test_habits_and_goals_can_be_created_without_a_space(self):
        habit = client_for(self.owner).post(reverse('recurrent'), {'title': 'x', 'times': 1, 'time_frame': 'W'}, format='json')
        goal = client_for(self.owner).post(reverse('goal'), {'title': 'x'}, format='json')

        self.assertEqual((habit.status_code, goal.status_code), (201, 201))


class SpaceAccessTests(AccessTestCase):

    def test_a_space_role_is_only_shown_to_members_of_that_space(self):
        url = reverse('spacerole-edit', args=[self.role.id])

        self.assertEqual(client_for(self.outsider).get(url).status_code, 404)
        self.assertEqual(client_for(self.member).get(url).status_code, 200)

    def test_removing_a_member_withdraws_the_invitations_they_sent(self):
        PendingInvite.objects.create(email='second.account@test.com', space=self.space, invited_by=self.member)
        kept = PendingInvite.objects.create(email='friend@test.com', space=self.space, invited_by=self.owner)

        client_for(self.owner).delete(reverse('space-member-remove', args=[self.space.id, self.member.id]))

        self.assertEqual(list(PendingInvite.objects.all()), [kept])

    def test_a_malformed_invite_token_is_just_not_found(self):
        client = client_for(self.outsider)
        client.raise_request_exception = False

        self.assertEqual(client.get(reverse('invite-details'), {'token': 'nonsense'}).status_code, 404)
        self.assertEqual(client.post(reverse('invite-accept'), {'token': 'nonsense'}, format='json').status_code, 404)


class FindingPeopleTests(AccessTestCase):

    def test_the_search_cannot_be_made_to_list_everybody(self):
        for term in (',', ' , ', '""', "''"):
            with self.subTest(term=term):
                response = client_for(self.outsider).get(reverse('search-user'), {'search': term})

                self.assertEqual(response.data['results'], [])

    @patch('Models.users.api.api.EMAIL_LOOKUP_RATE', '2/h', create=True)
    def test_asking_which_emails_are_registered_is_rate_limited(self):
        def ask(params):
            return APIClient().get(reverse('check-user-exists'), params).status_code

        self.assertEqual([ask({'email': 'a@test.com'}) for _ in range(3)], [200, 200, 429])
        self.assertEqual(ask({'username': 'acc_owner'}), 200)

    def test_there_is_no_password_login_besides_the_admin(self):
        self.assertEqual(self.client.get('/api-auth/login/').status_code, 404)
