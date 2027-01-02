"""
Which habits show up in which space is a two-way link, writable from both sides. Neither side may reach
into what belongs to somebody else.
"""
from django.test import TestCase
from django.urls import reverse
from rest_framework.test import APIClient

from Models.habits.models import RecurrentHabit
from Models.spaces.models import Space, SpaceRole
from Models.users.models import User


def make_user(username):
    return User.objects.create(username=username, email=f'{username}@test.com', firebase_uid=f'uid_{username}')


def make_space(owner, name):
    space = Space.objects.create(creator=owner, name=name)
    SpaceRole.objects.create(member=owner, space=space, role='admin')
    return space


def make_habit(owner, space, title):
    habit = RecurrentHabit.objects.create(owner=owner, title=title, times=1, time_frame='W')
    habit.spaces.add(space)
    return habit


class HabitSpaceLinkAccessTests(TestCase):

    def setUp(self):
        self.me = make_user('link_me')
        self.stranger = make_user('link_stranger')
        self.my_space = make_space(self.me, 'Mine')
        self.strangers_space = make_space(self.stranger, 'Theirs')
        self.my_habit = make_habit(self.me, self.my_space, 'My habit')
        self.strangers_habit = make_habit(self.stranger, self.strangers_space, 'Private habit')
        self.client = APIClient()
        self.client.force_authenticate(user=self.me)

    def test_a_habit_cannot_be_moved_into_a_space_the_owner_is_not_in(self):
        url = reverse('recurrent-detail', args=[self.my_habit.id])
        body = {'title': 'Rude words', 'times': 1, 'time_frame': 'W', 'spaces': [self.strangers_space.id]}

        for method in ('patch', 'put'):
            with self.subTest(method=method):
                response = getattr(self.client, method)(url, body, format='json')

                self.assertEqual(response.status_code, 403)
                self.assertEqual(list(self.my_habit.spaces.all()), [self.my_space])

    def test_a_habit_can_still_be_edited_and_moved_between_own_spaces(self):
        other_space = make_space(self.me, 'Also mine')
        url = reverse('recurrent-detail', args=[self.my_habit.id])

        response = self.client.patch(
            url, {'title': 'Renamed', 'times': 2, 'time_frame': 'W', 'spaces': [other_space.id]}, format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(list(self.my_habit.spaces.all()), [other_space])

    def test_a_space_cannot_pull_in_somebody_elses_habit(self):
        url = reverse('spaces-detail-simple', args=[self.my_space.id])

        response = self.client.patch(url, {'space_habits': [self.strangers_habit.id]}, format='json')

        self.assertEqual(response.status_code, 200)
        self.assertNotIn('Private habit', response.content.decode())
        self.assertEqual(list(self.strangers_habit.spaces.all()), [self.strangers_space])
        self.assertEqual(list(self.my_habit.spaces.all()), [self.my_space])

    def test_a_new_space_cannot_be_created_around_somebody_elses_habit(self):
        self.client.post(
            reverse('spaces'), {'name': 'Grab', 'space_habits': [self.strangers_habit.id]}, format='json'
        )

        self.assertEqual(list(self.strangers_habit.spaces.all()), [self.strangers_space])

    def test_a_member_cannot_detach_the_habits_of_a_space(self):
        SpaceRole.objects.create(member=self.stranger, space=self.my_space, role='member')
        self.client.force_authenticate(user=self.stranger)

        self.client.patch(reverse('spaces-detail-simple', args=[self.my_space.id]), {'space_habits': []}, format='json')

        self.assertEqual(list(self.my_habit.spaces.all()), [self.my_space])
