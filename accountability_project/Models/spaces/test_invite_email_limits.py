"""
Daily limits on invitation emails: per guest account, and per connection whoever sends them.
"""
from unittest.mock import patch

from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse
from rest_framework.test import APIClient

from Models.spaces.models import PendingInvite, Space, SpaceRole
from Models.users.models import User

SEND = 'Models.spaces.api.api.send_space_invite_email'


@patch(SEND)
class InviteEmailLimitTests(TestCase):

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.count = 0

    def sender(self, guest=True):
        """A user with a space of their own to invite into."""
        self.count += 1
        name = f'lim_{self.count}'
        user = User.objects.create(
            username=name, email=f'{name}@test.com', firebase_uid=f'uid_{name}', is_anonymous_firebase_user=guest
        )
        space = Space.objects.create(creator=user, name=name)
        SpaceRole.objects.create(member=user, space=space, role='admin')
        return user, space

    def invite(self, sender, username_email, **extra):
        user, space = sender
        client = APIClient()
        client.force_authenticate(user=user)
        return client.post(
            reverse('spacerole-invite'), {'username_email': username_email, 'role': 'member', 'space': space.id},
            format='json', **extra,
        )

    def send(self, sender, how_many, **extra):
        return [self.invite(sender, f'friend{i}@test.com', **extra).status_code for i in range(how_many)]

    def test_a_guest_sends_at_most_five_a_day(self, send_email):
        guest = self.sender()
        self.assertEqual(self.send(guest, 5), [200] * 5)
        earlier = PendingInvite.objects.get(email='friend0@test.com')

        refused = self.invite(guest, 'friend0@test.com')  # sending one again is an email too

        self.assertEqual(refused.status_code, 429)
        self.assertEqual(refused.data['error']['code'], 'RATE_LIMIT_EXCEEDED')
        self.assertEqual(refused.data['error']['meta'], {'limit': 5, 'window': 'day', 'action': 'invitation emails'})
        self.assertEqual(send_email.call_count, 5)
        self.assertEqual(PendingInvite.objects.get(email='friend0@test.com'), earlier)

    def test_new_guest_accounts_do_not_get_past_the_limit_of_the_connection(self, send_email):
        for _ in range(4):
            self.assertEqual(self.send(self.sender(), 5), [200] * 5)

        for guest in (True, False):
            with self.subTest(guest=guest):
                refused = self.invite(self.sender(guest=guest), 'one.more@test.com')

                self.assertEqual(refused.status_code, 429)
                self.assertEqual(refused.data['error']['meta']['limit'], 20)
        self.assertEqual(send_email.call_count, 20)

        elsewhere = self.invite(self.sender(), 'one.more@test.com', REMOTE_ADDR='10.0.0.2')
        self.assertEqual(elsewhere.status_code, 200)

    def test_a_registered_user_is_not_held_to_the_guest_limit(self, _send_email):
        self.assertEqual(self.send(self.sender(guest=False), 6), [200] * 6)

    def test_adding_somebody_who_has_an_account_sends_no_email_and_is_not_counted(self, send_email):
        guest = self.sender()
        self.assertEqual(self.send(guest, 5), [200] * 5)
        existing, _ = self.sender()
        other_space = Space.objects.create(creator=guest[0], name='Other')
        SpaceRole.objects.create(member=guest[0], space=other_space, role='admin')

        response = self.invite((guest[0], other_space), existing.username)

        self.assertEqual(response.status_code, 201)
        self.assertEqual(send_email.call_count, 5)
