"""
Signing up does not require confirming the email address, so an account may carry somebody else's. Adding
such an account by email sends an invitation to the address instead.
"""
from types import SimpleNamespace
from unittest.mock import patch

from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse
from rest_framework.test import APIClient

from Models.spaces.models import PendingInvite, Space, SpaceRole
from Models.users.models import Block, User

SEND = 'Models.spaces.api.api.send_space_invite_email'
GET_USER = 'Models.spaces.api.api.firebase_auth.get_user'
UPDATE_USER = 'Models.spaces.api.api.firebase_auth.update_user'


def make_user(username):
    return User.objects.create(username=username, email=f'{username}@test.com', firebase_uid=f'uid_{username}')


def firebase_record(email, verified):
    return SimpleNamespace(email=email, email_verified=verified)


def client_for(user):
    client = APIClient()
    client.force_authenticate(user=user)
    return client


@patch(SEND)
@patch(GET_USER)
class UnconfirmedEmailTests(TestCase):

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.me = make_user('conf_me')
        self.friend = make_user('conf_friend')
        self.space = Space.objects.create(creator=self.me, name='Mine')
        SpaceRole.objects.create(member=self.me, space=self.space, role='admin')

    def add(self, username_email):
        return client_for(self.me).post(
            reverse('spacerole-invite'), {'username_email': username_email, 'role': 'member', 'space': self.space.id}, format='json'
        )

    def is_member(self):
        return self.space.members.filter(pk=self.friend.pk).exists()

    def assert_invited_instead(self, response, send_email):
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(response.data['invited'])
        self.assertFalse(self.is_member())
        self.assertEqual(PendingInvite.objects.get().email, self.friend.email)
        self.assertEqual(send_email.call_args.kwargs['to_email'], self.friend.email)

    def test_a_confirmed_account_is_added_directly(self, get_user, send_email):
        get_user.return_value = firebase_record(self.friend.email.upper(), True)

        self.assertEqual(self.add(self.friend.email).status_code, 201)

        get_user.assert_called_once_with('uid_conf_friend')
        self.assertTrue(self.is_member())
        send_email.assert_not_called()

    def test_an_unconfirmed_account_gets_an_invitation_instead(self, get_user, send_email):
        get_user.return_value = firebase_record(self.friend.email, False)

        self.assert_invited_instead(self.add(self.friend.email.upper()), send_email)

    def test_a_confirmation_of_another_address_does_not_count(self, get_user, send_email):
        get_user.return_value = firebase_record('other@test.com', True)

        self.assert_invited_instead(self.add(self.friend.email), send_email)

    def test_when_firebase_cannot_be_asked_an_invitation_is_sent(self, get_user, send_email):
        get_user.side_effect = RuntimeError('unreachable')

        with self.assertLogs('Models.spaces.api.api', 'WARNING'):
            response = self.add(self.friend.email)

        self.assert_invited_instead(response, send_email)

    def test_adding_by_username_needs_no_confirmation(self, get_user, send_email):
        self.assertEqual(self.add(self.friend.username).status_code, 201)

        get_user.assert_not_called()
        send_email.assert_not_called()

    def test_a_member_or_a_blocked_person_is_not_emailed(self, get_user, send_email):
        get_user.return_value = firebase_record(self.friend.email, False)
        Block.objects.create(blocker=self.friend, blocked=self.me)
        self.assertEqual(self.add(self.friend.email).data['error']['code'], 'USER_CANNOT_BE_ADDED')

        Block.objects.all().delete()
        SpaceRole.objects.create(member=self.friend, space=self.space, role='member')
        self.assertEqual(self.add(self.friend.email).data['error']['code'], 'ALREADY_SPACE_MEMBER')

        send_email.assert_not_called()
        self.assertFalse(PendingInvite.objects.exists())

    @patch(UPDATE_USER)
    def test_opening_the_invitation_adds_them_and_confirms_the_address(self, update_user, get_user, _send_email):
        get_user.return_value = firebase_record(self.friend.email, False)
        self.add(self.friend.email)

        with self.captureOnCommitCallbacks(execute=True):
            response = client_for(self.friend).post(
                reverse('invite-accept'), {'token': str(PendingInvite.objects.get().token)}, format='json'
            )

        self.assertEqual(response.status_code, 201, response.data)
        self.assertTrue(self.is_member())
        update_user.assert_called_once_with('uid_conf_friend', email_verified=True)
