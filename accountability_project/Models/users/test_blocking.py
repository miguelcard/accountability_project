from unittest.mock import patch

from django.test import TestCase
from django.urls import reverse
from rest_framework.test import APIClient

from Models.spaces.models import PendingInvite, Space, SpaceRole
from Models.users.account_deletion import delete_account
from Models.users.models import Block, User

DELETE_FIREBASE = 'Models.users.account_deletion.firebase_auth.delete_user'


def make_user(username):
    return User.objects.create(username=username, email=f'{username}@test.com', firebase_uid=f'uid_{username}')


def make_space(owner, name='Space'):
    space = Space.objects.create(creator=owner, name=name)
    SpaceRole.objects.create(member=owner, space=space, role='admin')
    return space


def client_for(user):
    client = APIClient()
    client.force_authenticate(user=user)
    return client


class BlockingTestCase(TestCase):
    """`me` blocks `pest`, whom they met in `shared`."""

    def setUp(self):
        self.me = make_user('blk_me')
        self.pest = make_user('blk_pest')
        self.stranger = make_user('blk_stranger')
        self.shared = make_space(self.pest, 'Shared')
        SpaceRole.objects.create(member=self.me, space=self.shared, role='member')

    def block(self, who=None, user=None):
        return client_for(who or self.me).post(reverse('blocks'), {'user_id': (user or self.pest).id}, format='json')

    def add(self, who, space, username_email):
        return client_for(who).post(
            reverse('spacerole-invite'), {'username_email': username_email, 'role': 'member', 'space': space.id}, format='json'
        )


class BlockListTests(BlockingTestCase):

    def test_blocking_lists_the_person_and_can_be_undone(self):
        self.assertEqual(self.block().status_code, 201)
        self.assertEqual(self.block().status_code, 201)  # twice is the same block

        listed = client_for(self.me).get(reverse('blocks'))
        self.assertEqual(
            [dict(item) for item in listed.data],
            [{'id': self.pest.id, 'username': 'blk_pest', 'name': None, 'avatar_seed': None}],
        )
        self.assertEqual(client_for(self.pest).get(reverse('blocks')).data, [])

        self.assertEqual(client_for(self.me).delete(reverse('unblock', args=[self.pest.id])).status_code, 204)
        self.assertFalse(Block.objects.exists())

    def test_only_somebody_from_a_shared_space_can_be_blocked(self):
        self.assertEqual(self.block(user=self.stranger).status_code, 404)
        self.assertEqual(self.block(user=self.me).status_code, 400)
        self.assertFalse(Block.objects.exists())

    def test_only_the_one_who_blocked_can_lift_it(self):
        self.block()

        client_for(self.pest).delete(reverse('unblock', args=[self.pest.id]))
        client_for(self.pest).delete(reverse('unblock', args=[self.me.id]))

        self.assertEqual(Block.objects.count(), 1)

    def test_unanswered_invitations_between_the_two_are_withdrawn(self):
        other = make_space(self.pest, 'Other')
        mine = make_space(self.me, 'Mine')
        PendingInvite.objects.create(email=self.me.email.upper(), space=other, invited_by=self.pest)
        PendingInvite.objects.create(email=self.pest.email, space=mine, invited_by=self.me)
        unrelated = PendingInvite.objects.create(email='somebody@test.com', space=other, invited_by=self.pest)

        self.block()

        self.assertEqual(list(PendingInvite.objects.all()), [unrelated])

    @patch(DELETE_FIREBASE)
    def test_blocks_go_with_a_deleted_account(self, _delete):
        self.block()

        delete_account(self.pest)

        self.assertFalse(Block.objects.exists())


@patch('Models.spaces.api.api.email_is_confirmed', return_value=True)
class BlockEffectTests(BlockingTestCase):

    def test_the_blocked_person_cannot_add_the_blocker_and_is_not_told_why(self, _confirmed):
        self.block()
        space = make_space(self.pest, 'Trap')

        for username_email in (self.me.username, self.me.email.upper()):
            with self.subTest(username_email=username_email):
                response = self.add(self.pest, space, username_email)

                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.data['error']['code'], 'USER_CANNOT_BE_ADDED')
                self.assertEqual(response.data['detail'], 'This user cannot be added.')
        self.assertFalse(space.members.filter(pk=self.me.pk).exists())

    def test_the_blocker_cannot_add_them_either_until_unblocking(self, _confirmed):
        self.block()
        space = make_space(self.me, 'Mine')

        response = self.add(self.me, space, self.pest.username)
        self.assertEqual(response.status_code, 400)
        self.assertIn('You have blocked this user', response.data['detail'])

        client_for(self.me).delete(reverse('unblock', args=[self.pest.id]))
        self.assertEqual(self.add(self.me, space, self.pest.username).status_code, 201)

    def test_neither_finds_the_other_in_the_username_search(self, _confirmed):
        def found(who, term):
            response = client_for(who).get(reverse('search-user'), {'search': term})
            return [user['username'] for user in response.data['results']]

        self.assertIn('blk_me', found(self.pest, 'blk_'))
        self.block()

        self.assertEqual(sorted(found(self.pest, 'blk_')), ['blk_pest', 'blk_stranger'])
        self.assertEqual(sorted(found(self.me, 'blk_')), ['blk_me', 'blk_stranger'])
        self.assertEqual(sorted(found(self.stranger, 'blk_')), ['blk_me', 'blk_pest', 'blk_stranger'])
