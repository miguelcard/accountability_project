from datetime import timedelta
from io import StringIO
from threading import Barrier, Thread
from unittest.mock import patch

from django.core.cache import cache
from django.core.management import call_command
from django.db import connection, transaction
from django.core.management.base import CommandError
from django.test import TestCase, TransactionTestCase, skipUnlessDBFeature
from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from Models.habits.models import RecurrentHabit
from Models.users.models import User
from .models import Space, SpaceRole, PendingInvite, MAX_CREATED_SPACES_PER_USER, MAX_MEMBERS_PER_SPACE_FREE_TIER, is_member_limit_error


# ─── Helpers ──────────────────────────────────────────────────────────────────

def make_user(username: str, email: str, anonymous: bool = False) -> User:
    return User.objects.create(
        username=username,
        email=email,
        firebase_uid=f'uid_{username}',
        is_anonymous_firebase_user=anonymous,
    )


def make_space(creator: User, name: str = 'Test Space') -> Space:
    space = Space.objects.create(creator=creator, name=name)
    SpaceRole.objects.create(member=creator, space=space, role='admin')
    return space


# ─── Existing space creation limit tests ─────────────────────────────────────

class SpaceCreationLimitTests(TestCase):
    def setUp(self):
        # Create a test user
        self.user = User.objects.create_user(
            username='testuser',
            email='test@example.com',
            password='testpass123',
            name='Dummy'
        )

    def test_space_creation_limit(self):
        # Create spaces up to the limit
        spaces = []
        for i in range(MAX_CREATED_SPACES_PER_USER):
            space = Space.objects.create(
                creator=self.user,
                name=f'Test Space {i+1}'
            )
            spaces.append(space)

        # Attempt to create one more space (should raise ValidationError)
        with self.assertRaises(ValidationError) as context:
            Space.objects.create(
                creator=self.user,
                name='One Space Too Many'
            )

        self.assertIn('creator', context.exception.message_dict)

    def test_space_editing_no_limit(self):
        # Create a space
        space = Space.objects.create(
            creator=self.user,
            name='Original Space Name'
        )

        # Should be able to edit the space even if user is at their limit
        # First, create remaining spaces up to the limit
        for i in range(MAX_CREATED_SPACES_PER_USER - 1):
            Space.objects.create(
                creator=self.user,
                name=f'Additional Space {i+1}'
            )

        # Now edit the original space (should not raise ValidationError)
        try:
            space.name = 'Updated Space Name'
            space.save()
        except ValidationError:
            self.fail("ValidationError was raised when editing an existing space")

        # Verify the change was saved
        updated_space = Space.objects.get(pk=space.pk)
        self.assertEqual(updated_space.name, 'Updated Space Name')


# ─── PendingInvite model ──────────────────────────────────────────────────────

class PendingInviteModelTests(TestCase):
    def setUp(self):
        self.admin = make_user('admin', 'admin@test.com')
        self.space = make_space(self.admin)

    def test_is_valid_fresh_invite(self):
        invite = PendingInvite.objects.create(
            email='new@test.com', space=self.space, invited_by=self.admin
        )
        self.assertTrue(invite.is_valid)

    def test_is_valid_accepted_invite(self):
        invite = PendingInvite.objects.create(
            email='new@test.com', space=self.space, invited_by=self.admin,
            accepted=True,
        )
        self.assertFalse(invite.is_valid)

    def test_is_valid_expired_invite(self):
        invite = PendingInvite.objects.create(
            email='new@test.com', space=self.space, invited_by=self.admin,
            expires_at=timezone.now() - timedelta(hours=1),
        )
        self.assertFalse(invite.is_valid)

    def test_token_is_unique(self):
        a = PendingInvite.objects.create(email='a@test.com', space=self.space)
        b = PendingInvite.objects.create(email='b@test.com', space=self.space)
        self.assertNotEqual(a.token, b.token)


class CleanupExpiredInvitesCommandTests(TestCase):
    def setUp(self):
        self.admin = make_user('cleanup_admin', 'cleanup_admin@test.com')
        self.space = make_space(self.admin)

    def _invite(self, email, expired_days_ago=None, **extra):
        expires_at = (
            timezone.now() - timedelta(days=expired_days_ago)
            if expired_days_ago is not None
            else timezone.now() + timedelta(days=1)
        )
        return PendingInvite.objects.create(
            email=email, space=self.space, invited_by=self.admin,
            expires_at=expires_at, **extra,
        )

    def _run(self, *args):
        output = StringIO()
        call_command('cleanup_expired_invites', *args, stdout=output)
        return output.getvalue()

    def test_default_retention_deletes_only_invites_expired_over_30_days_ago(self):
        old = self._invite('old@test.com', expired_days_ago=31)
        recent = self._invite('recent@test.com', expired_days_ago=2)
        fresh = self._invite('fresh@test.com')

        out = self._run()

        self.assertFalse(PendingInvite.objects.filter(pk=old.pk).exists())
        self.assertTrue(PendingInvite.objects.filter(pk=recent.pk).exists())
        self.assertTrue(PendingInvite.objects.filter(pk=fresh.pk).exists())
        self.assertIn('Deleted 1 expired pending invite(s).', out)

    def test_accepted_invites_are_never_deleted(self):
        accepted = self._invite(
            'accepted@test.com', expired_days_ago=90,
            accepted=True, accepted_at=timezone.now() - timedelta(days=95),
        )

        self._run()
        self._run('--older-than-days', '0')

        self.assertTrue(PendingInvite.objects.filter(pk=accepted.pk).exists())

    def test_older_than_days_zero_deletes_everything_expired(self):
        just_expired = self._invite('just@test.com', expired_days_ago=0)
        fresh = self._invite('fresh@test.com')

        self._run('--older-than-days', '0')

        self.assertFalse(PendingInvite.objects.filter(pk=just_expired.pk).exists())
        self.assertTrue(PendingInvite.objects.filter(pk=fresh.pk).exists())

    def test_custom_retention_window(self):
        eight_days = self._invite('eight@test.com', expired_days_ago=8)
        three_days = self._invite('three@test.com', expired_days_ago=3)

        self._run('--older-than-days', '7')

        self.assertFalse(PendingInvite.objects.filter(pk=eight_days.pk).exists())
        self.assertTrue(PendingInvite.objects.filter(pk=three_days.pk).exists())

    def test_negative_retention_is_rejected(self):
        invite = self._invite('old@test.com', expired_days_ago=90)

        with self.assertRaises(CommandError):
            self._run('--older-than-days', '-1')

        self.assertTrue(PendingInvite.objects.filter(pk=invite.pk).exists())

    def test_dry_run_does_not_delete_invites(self):
        old = self._invite('dryrun@test.com', expired_days_ago=60)

        out = self._run('--dry-run')

        self.assertTrue(PendingInvite.objects.filter(pk=old.pk).exists())
        self.assertIn('Dry run: 1 expired pending invite(s) would be deleted.', out)

    def test_does_not_delete_spaces_or_roles(self):
        self._invite('old@test.com', expired_days_ago=60)

        self._run()

        self.assertTrue(Space.objects.filter(pk=self.space.pk).exists())
        self.assertTrue(SpaceRole.objects.filter(space=self.space, member=self.admin).exists())

    def test_logs_deleted_count(self):
        self._invite('old@test.com', expired_days_ago=60)

        with self.assertLogs('Models.spaces.management.commands.cleanup_expired_invites', level='INFO') as logs:
            self._run()

        self.assertIn('deleted 1 pending invite(s)', logs.output[0])

    def test_empty_table_is_a_noop(self):
        self.assertIn('Deleted 0 expired pending invite(s).', self._run())

    def test_expired_within_retention_still_reports_expired_via_api(self):
        """A recently expired invite survives cleanup, so the details endpoint says 'expired'."""
        recent = self._invite('recent@test.com', expired_days_ago=2)
        self._run()
        client = APIClient()
        client.force_authenticate(user=make_user('viewer', 'viewer@anon.firebase', anonymous=True))

        resp = client.get(reverse('invite-details'), {'token': str(recent.token)})

        self.assertEqual(resp.status_code, 400)
        self.assertIn('expired', resp.data['detail'])

    def test_purged_invite_returns_friendly_404_via_api(self):
        old = self._invite('old@test.com', expired_days_ago=60)
        token = str(old.token)
        self._run()
        client = APIClient()
        client.force_authenticate(user=make_user('viewer', 'viewer@anon.firebase', anonymous=True))

        resp = client.get(reverse('invite-details'), {'token': token})

        self.assertEqual(resp.status_code, 404)
        self.assertEqual(resp.data['detail'], 'This invite link is invalid or has expired.')


# ─── SpaceRoleInviteApiView — new email path ──────────────────────────────────

class InviteNewEmailTests(TestCase):
    """
    When the invited email doesn't exist in the DB, the endpoint should create
    a PendingInvite and send the email via Resend (mocked).
    """

    def setUp(self):
        cache.clear()
        self.client = APIClient()
        self.admin = make_user('admin', 'admin@test.com')
        self.space = make_space(self.admin)
        self.client.force_authenticate(user=self.admin)
        self.url = reverse('spacerole-invite')

    @patch('Models.spaces.api.api.send_space_invite_email')
    def test_invite_unknown_email_creates_pending_invite(self, mock_send):
        resp = self.client.post(self.url, {
            'username_email': 'newperson@example.com',
            'role': 'member',
            'space': self.space.id,
        })
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(PendingInvite.objects.filter(email='newperson@example.com', space=self.space).exists())
        mock_send.assert_called_once()

    @patch('Models.spaces.api.api.send_space_invite_email')
    def test_invite_email_with_a_plus_sign(self, mock_send):
        resp = self.client.post(self.url, {
            'username_email': 'new.person+habits@example.com',
            'role': 'member',
            'space': self.space.id,
        })
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(PendingInvite.objects.filter(email='new.person+habits@example.com', space=self.space).exists())
        self.assertEqual(mock_send.call_args.kwargs['to_email'], 'new.person+habits@example.com')

    @patch('Models.spaces.api.api.email_is_confirmed', return_value=True)
    def test_adds_an_existing_user_whose_email_has_a_plus_sign(self, _confirmed):
        user = make_user('plus_user', 'plus+habits@example.com')
        resp = self.client.post(self.url, {
            'username_email': 'Plus+Habits@example.com',
            'role': 'member',
            'space': self.space.id,
        })
        self.assertEqual(resp.status_code, 201)
        self.assertTrue(SpaceRole.objects.filter(member=user, space=self.space).exists())

    @patch('Models.spaces.api.api.send_space_invite_email')
    def test_invite_unknown_email_sends_correct_args(self, mock_send):
        self.client.post(self.url, {
            'username_email': 'newperson@example.com',
            'role': 'member',
            'space': self.space.id,
        })
        call_kwargs = mock_send.call_args.kwargs
        self.assertEqual(call_kwargs['to_email'], 'newperson@example.com')
        self.assertEqual(call_kwargs['space_name'], self.space.name)
        self.assertEqual(call_kwargs['invited_by_username'], self.admin.username)
        self.assertIn('invite=', call_kwargs['invite_link'])

    @patch('Models.spaces.api.api.send_space_invite_email')
    def test_reinviting_same_email_replaces_old_invite(self, mock_send):
        # First invite
        self.client.post(self.url, {
            'username_email': 'newperson@example.com',
            'role': 'member',
            'space': self.space.id,
        })
        first_token = PendingInvite.objects.get(email='newperson@example.com').token

        # Re-invite — should delete the old one and create a fresh token
        self.client.post(self.url, {
            'username_email': 'newperson@example.com',
            'role': 'member',
            'space': self.space.id,
        })
        invites = PendingInvite.objects.filter(email='newperson@example.com', space=self.space)
        self.assertEqual(invites.count(), 1)
        self.assertNotEqual(invites.first().token, first_token)

    @patch('Models.spaces.api.api.send_space_invite_email', side_effect=Exception('Resend down'))
    def test_email_failure_cleans_up_invite(self, mock_send):
        resp = self.client.post(self.url, {
            'username_email': 'newperson@example.com',
            'role': 'member',
            'space': self.space.id,
        })
        self.assertEqual(resp.status_code, 500)
        # Invite must not persist when email delivery fails
        self.assertFalse(PendingInvite.objects.filter(email='newperson@example.com').exists())

    @patch('Models.spaces.api.api.send_space_invite_email')
    def test_provider_rejection_returns_503_and_cleans_up_invite(self, mock_send):
        from resend.exceptions import ResendError
        mock_send.side_effect = ResendError.__new__(ResendError)  # skip SDK-version-specific __init__ args
        resp = self.client.post(self.url, {
            'username_email': 'newperson@example.com',
            'role': 'member',
            'space': self.space.id,
        })
        self.assertEqual(resp.status_code, 503)
        self.assertIn("can't send invitation emails", resp.json()['detail'])
        self.assertFalse(PendingInvite.objects.filter(email='newperson@example.com').exists())

    @patch('Models.spaces.api.api.email_is_confirmed', return_value=True)
    @patch('Models.spaces.api.api.send_space_invite_email')
    def test_invite_existing_user_uses_normal_path(self, mock_send, _confirmed):
        existing = make_user('existing', 'existing@test.com')
        resp = self.client.post(self.url, {
            'username_email': 'existing@test.com',
            'role': 'member',
            'space': self.space.id,
        })
        # Normal path → 201 Created, no PendingInvite, no email
        self.assertEqual(resp.status_code, 201)
        self.assertFalse(PendingInvite.objects.filter(email='existing@test.com').exists())
        mock_send.assert_not_called()

    @patch('Models.spaces.api.api.email_is_confirmed', return_value=True)
    @patch('Models.spaces.api.api.send_space_invite_email')
    def test_invite_existing_user_by_email_is_case_insensitive(self, mock_send, _confirmed):
        make_user('existing', 'existing@test.com')
        resp = self.client.post(self.url, {
            'username_email': 'Existing@Test.com',
            'role': 'member',
            'space': self.space.id,
        })
        self.assertEqual(resp.status_code, 201)
        self.assertFalse(PendingInvite.objects.exists())
        mock_send.assert_not_called()

    @patch('Models.spaces.api.api.send_space_invite_email')
    def test_invite_existing_user_by_username_is_case_insensitive(self, mock_send):
        existing = make_user('miggy', 'miggy@test.com')
        resp = self.client.post(self.url, {
            'username_email': 'MiGgY',
            'role': 'member',
            'space': self.space.id,
        })
        self.assertEqual(resp.status_code, 201)
        self.assertTrue(SpaceRole.objects.filter(member=existing, space=self.space).exists())

    @patch('Models.spaces.api.api.send_space_invite_email')
    def test_reinviting_email_with_different_case_replaces_old_invite(self, mock_send):
        for email in ('NewPerson@Example.com', 'newperson@example.com'):
            self.client.post(self.url, {'username_email': email, 'role': 'member', 'space': self.space.id})
        invites = PendingInvite.objects.filter(space=self.space)
        self.assertEqual(invites.count(), 1)
        self.assertEqual(invites.first().email, 'newperson@example.com')


# ─── InviteDetailsApiView ─────────────────────────────────────────────────────

class InviteDetailsTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.anon = make_user('anon', 'anon@anon.firebase', anonymous=True)
        self.client.force_authenticate(user=self.anon)
        self.admin = make_user('admin2', 'admin2@test.com')
        self.space = make_space(self.admin)
        self.invite = PendingInvite.objects.create(
            email='invited@test.com', space=self.space, invited_by=self.admin
        )
        self.url = reverse('invite-details')

    def test_valid_token_returns_space_name_and_masked_email(self):
        resp = self.client.get(self.url, {'token': str(self.invite.token)})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data['space_name'], self.space.name)
        # Email starts with 'in', so masked form is 'in***@test.com'
        self.assertEqual(resp.data['masked_email'], 'in***@test.com')

    def test_missing_token_returns_400(self):
        resp = self.client.get(self.url)
        self.assertEqual(resp.status_code, 400)

    def test_unknown_token_returns_404(self):
        resp = self.client.get(self.url, {'token': 'aaaaaaaa-0000-0000-0000-000000000000'})
        self.assertEqual(resp.status_code, 404)

    def test_expired_token_returns_400(self):
        self.invite.expires_at = timezone.now() - timedelta(hours=1)
        self.invite.save()
        resp = self.client.get(self.url, {'token': str(self.invite.token)})
        self.assertEqual(resp.status_code, 400)

    def test_already_accepted_returns_400(self):
        self.invite.accepted = True
        self.invite.save()
        resp = self.client.get(self.url, {'token': str(self.invite.token)})
        self.assertEqual(resp.status_code, 400)

    def test_no_email_param_means_no_email_matches_field(self):
        resp = self.client.get(self.url, {'token': str(self.invite.token)})
        self.assertNotIn('email_matches', resp.data)

    def test_email_param_matching_invite_is_case_and_space_insensitive(self):
        resp = self.client.get(self.url, {'token': str(self.invite.token), 'email': '  Invited@TEST.com '})
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.data['email_matches'])

    def test_email_param_not_matching_invite_is_reported(self):
        resp = self.client.get(self.url, {'token': str(self.invite.token), 'email': 'invited0@test.com'})
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(resp.data['email_matches'])


# ─── InviteAcceptApiView ──────────────────────────────────────────────────────

class InviteAcceptTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.admin = make_user('admin3', 'admin3@test.com')
        self.space = make_space(self.admin)
        self.invite = PendingInvite.objects.create(
            email='joiner@test.com', space=self.space, invited_by=self.admin
        )
        self.url = reverse('invite-accept')

    def _joiner(self, email: str = 'joiner@test.com') -> User:
        return make_user('joiner', email)

    def test_happy_path_creates_spacerole(self):
        joiner = self._joiner()
        self.client.force_authenticate(user=joiner)
        resp = self.client.post(self.url, {'token': str(self.invite.token)})
        self.assertEqual(resp.status_code, 201)
        self.assertTrue(SpaceRole.objects.filter(member=joiner, space=self.space).exists())

    def test_happy_path_marks_invite_accepted(self):
        joiner = self._joiner()
        self.client.force_authenticate(user=joiner)
        self.client.post(self.url, {'token': str(self.invite.token)})
        self.invite.refresh_from_db()
        self.assertTrue(self.invite.accepted)
        self.assertIsNotNone(self.invite.accepted_at)

    def test_anonymous_user_is_rejected(self):
        anon = make_user('anon2', 'anon2@anon.firebase', anonymous=True)
        self.client.force_authenticate(user=anon)
        resp = self.client.post(self.url, {'token': str(self.invite.token)})
        self.assertEqual(resp.status_code, 403)

    def test_expired_invite_is_rejected(self):
        self.invite.expires_at = timezone.now() - timedelta(hours=1)
        self.invite.save()
        joiner = self._joiner()
        self.client.force_authenticate(user=joiner)
        resp = self.client.post(self.url, {'token': str(self.invite.token)})
        self.assertEqual(resp.status_code, 400)

    def test_already_accepted_invite_is_rejected(self):
        self.invite.accepted = True
        self.invite.accepted_at = timezone.now()
        self.invite.save()
        joiner = self._joiner()
        self.client.force_authenticate(user=joiner)
        resp = self.client.post(self.url, {'token': str(self.invite.token)})
        self.assertEqual(resp.status_code, 400)

    def test_wrong_email_is_rejected(self):
        wrong_user = make_user('wrongperson', 'wrong@test.com')
        self.client.force_authenticate(user=wrong_user)
        resp = self.client.post(self.url, {'token': str(self.invite.token)})
        self.assertEqual(resp.status_code, 403)

    def test_email_comparison_is_case_insensitive(self):
        # User email has different casing than the invite email
        joiner = make_user('joiner_caps', 'JOINER@TEST.COM')
        self.client.force_authenticate(user=joiner)
        resp = self.client.post(self.url, {'token': str(self.invite.token)})
        self.assertEqual(resp.status_code, 201)

    def test_missing_token_returns_400(self):
        joiner = self._joiner()
        self.client.force_authenticate(user=joiner)
        resp = self.client.post(self.url, {})
        self.assertEqual(resp.status_code, 400)

    def test_double_accept_is_idempotent_not_duplicate(self):
        """A second accept call on the same token must not create a second SpaceRole."""
        joiner = self._joiner()
        self.client.force_authenticate(user=joiner)
        self.client.post(self.url, {'token': str(self.invite.token)})
        resp2 = self.client.post(self.url, {'token': str(self.invite.token)})
        self.assertEqual(resp2.status_code, 400)
        self.assertEqual(SpaceRole.objects.filter(member=joiner, space=self.space).count(), 1)

    @patch('Models.spaces.api.api.firebase_auth.update_user')
    def test_accepting_marks_the_firebase_email_as_verified(self, mock_update_user):
        joiner = self._joiner()
        self.client.force_authenticate(user=joiner)
        with self.captureOnCommitCallbacks(execute=True):
            resp = self.client.post(self.url, {'token': str(self.invite.token)})
        self.assertEqual(resp.status_code, 201)
        mock_update_user.assert_called_once_with(joiner.firebase_uid, email_verified=True)

    @patch('Models.spaces.api.api.firebase_auth.update_user', side_effect=Exception('firebase down'))
    def test_firebase_failure_does_not_fail_the_accept(self, _mock):
        joiner = self._joiner()
        self.client.force_authenticate(user=joiner)
        with self.captureOnCommitCallbacks(execute=True):
            resp = self.client.post(self.url, {'token': str(self.invite.token)})
        self.assertEqual(resp.status_code, 201)
        self.assertTrue(SpaceRole.objects.filter(member=joiner, space=self.space).exists())

    @patch('Models.spaces.api.api.firebase_auth.update_user')
    def test_rejected_accept_does_not_mark_email_verified(self, mock_update_user):
        wrong_user = make_user('wrongperson', 'wrong@test.com')
        self.client.force_authenticate(user=wrong_user)
        with self.captureOnCommitCallbacks(execute=True):
            resp = self.client.post(self.url, {'token': str(self.invite.token)})
        self.assertEqual(resp.status_code, 403)
        mock_update_user.assert_not_called()



class SpaceAddedPushTests(TestCase):
    def setUp(self):
        cache.clear()
        self.client = APIClient()
        self.admin = make_user('admin2', 'admin2@test.com')
        self.member = make_user('member2', 'member2@test.com')
        self.space = make_space(self.admin)
        self.client.force_authenticate(user=self.admin)
        self.url = reverse('spacerole-invite')

    @patch('Models.spaces.api.api.notify_user')
    def test_push_sent_to_added_user_after_commit(self, mock_notify):
        with self.captureOnCommitCallbacks(execute=True):
            resp = self.client.post(self.url, {'username_email': 'member2', 'role': 'member', 'space': self.space.id})
        self.assertEqual(resp.status_code, 201)
        mock_notify.assert_called_once()
        self.assertEqual(mock_notify.call_args.args[0], self.member)

    @patch('Models.spaces.api.api.notify_user')
    def test_no_push_before_commit(self, mock_notify):
        self.client.post(self.url, {'username_email': 'member2', 'role': 'member', 'space': self.space.id})
        mock_notify.assert_not_called()

    @patch('Models.spaces.api.api.notify_user')
    def test_self_add_is_rejected_without_push_and_keeps_admin_role(self, mock_notify):
        with self.captureOnCommitCallbacks(execute=True):
            resp = self.client.post(self.url, {'username_email': 'admin2', 'role': 'member', 'space': self.space.id})
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.data['error']['code'], 'ALREADY_SPACE_MEMBER')
        self.assertEqual(SpaceRole.objects.get(member=self.admin, space=self.space).role, 'admin')
        mock_notify.assert_not_called()

    @patch('Models.spaces.api.api.notify_user')
    def test_no_push_when_surrounding_transaction_rolls_back(self, mock_notify):
        with self.captureOnCommitCallbacks(execute=True):
            try:
                with transaction.atomic():
                    self.client.post(self.url, {'username_email': 'member2', 'role': 'member', 'space': self.space.id})
                    raise RuntimeError('force rollback after the role was created')
            except RuntimeError:
                pass
        self.assertFalse(SpaceRole.objects.filter(member=self.member, space=self.space).exists())
        mock_notify.assert_not_called()

    @patch('Models.spaces.api.api.notify_user')
    def test_push_content_names_actor_and_space_only(self, mock_notify):
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(self.url, {'username_email': 'member2', 'role': 'member', 'space': self.space.id})
        kwargs = mock_notify.call_args.kwargs
        self.assertEqual(kwargs['body'], f'admin2 added you to {self.space.name}')
        self.assertEqual(kwargs['data'], {'type': 'space_added', 'space_id': self.space.id})
        # Lock-screen safe: no email addresses or other personal data in the payload.
        everything = f"{kwargs['title']} {kwargs['body']} {kwargs['data']}"
        self.assertNotIn('@', everything)

    @patch('Models.spaces.api.api.notify_user')
    def test_no_push_when_add_fails_validation(self, mock_notify):
        resp_before = SpaceRole.objects.count()
        with self.captureOnCommitCallbacks(execute=True):
            resp = self.client.post(self.url, {'username_email': 'nobody_here', 'role': 'member', 'space': self.space.id})
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(SpaceRole.objects.count(), resp_before)
        mock_notify.assert_not_called()


# ─── Max members per space (free tier) ───────────────────────────────────────

class SpaceMemberLimitTests(TestCase):
    def setUp(self):
        cache.clear()
        self.client = APIClient()
        self.limit = MAX_MEMBERS_PER_SPACE_FREE_TIER
        self.admin = make_user('limit_admin', 'limit_admin@test.com')
        self.space = make_space(self.admin)  # 1 member (the creator)
        self.client.force_authenticate(user=self.admin)
        self.url = reverse('spacerole-invite')

    def _add_members(self, total_members):
        """Adds users straight through the model until the space has `total_members` members."""
        n = self.space.spaceroles.count()
        while n < total_members:
            n += 1
            user = make_user(f'filler{n}', f'filler{n}@test.com')
            SpaceRole.objects.create(member=user, space=self.space, role='member')

    def _pending(self, email, **extra):
        return PendingInvite.objects.create(email=email, space=self.space, invited_by=self.admin, **extra)

    def _assert_limit_error(self, resp):
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.data['error']['code'], 'SPACE_MEMBER_LIMIT_REACHED')
        self.assertEqual(resp.data['error']['meta']['limit'], self.limit)

    # model level

    def test_free_tier_limit_is_seven(self):
        self.assertEqual(self.space.member_limit, 7)

    def test_space_can_fill_up_to_the_limit(self):
        self._add_members(self.limit)
        self.assertEqual(self.space.spaceroles.count(), self.limit)

    def test_model_rejects_member_over_the_limit(self):
        self._add_members(self.limit)
        extra = make_user('one_too_many', 'one_too_many@test.com')
        with self.assertRaises(ValidationError) as ctx:
            SpaceRole.objects.create(member=extra, space=self.space, role='member')
        self.assertTrue(is_member_limit_error(ctx.exception))
        self.assertFalse(SpaceRole.objects.filter(member=extra, space=self.space).exists())

    def test_model_allows_changing_role_of_existing_member_in_full_space(self):
        self._add_members(self.limit)
        role = self.space.spaceroles.exclude(member=self.admin).first()
        role.role = 'admin'
        role.save()
        role.refresh_from_db()
        self.assertEqual(role.role, 'admin')
        self.assertEqual(self.space.spaceroles.count(), self.limit)

    def test_model_rejects_re_adding_existing_member_in_full_space(self):
        self._add_members(self.limit)
        role = self.space.spaceroles.exclude(member=self.admin).first()
        original_role = role.role
        with self.assertRaises(ValidationError):
            SpaceRole.objects.create(member=role.member, space=self.space, role='admin')
        self.assertEqual(self.space.spaceroles.count(), self.limit)
        role.refresh_from_db()
        self.assertEqual(role.role, original_role)

    def test_removing_a_member_frees_a_seat(self):
        self._add_members(self.limit)
        self.space.spaceroles.exclude(member=self.admin).first().delete()
        newcomer = make_user('newcomer', 'newcomer@test.com')
        SpaceRole.objects.create(member=newcomer, space=self.space, role='member')
        self.assertEqual(self.space.spaceroles.count(), self.limit)

    def test_expired_and_accepted_invites_do_not_hold_a_seat(self):
        self._add_members(self.limit - 1)
        self._pending('expired@test.com', expires_at=timezone.now() - timedelta(hours=1))
        self._pending('accepted@test.com', accepted=True)
        self.assertFalse(self.space.is_full(include_pending_invites=True))

    # existing user path

    def test_api_rejects_adding_existing_user_to_full_space(self):
        self._add_members(self.limit)
        make_user('late_user', 'late_user@test.com')
        resp = self.client.post(self.url, {'username_email': 'late_user', 'role': 'member', 'space': self.space.id})
        self._assert_limit_error(resp)
        self.assertEqual(self.space.spaceroles.count(), self.limit)

    def test_api_adds_existing_user_to_the_last_free_seat(self):
        self._add_members(self.limit - 1)
        make_user('last_seat', 'last_seat@test.com')
        resp = self.client.post(self.url, {'username_email': 'last_seat', 'role': 'member', 'space': self.space.id})
        self.assertEqual(resp.status_code, 201)
        self.assertEqual(self.space.spaceroles.count(), self.limit)

    def test_api_pending_invites_hold_seats_against_adding_existing_users(self):
        self._add_members(self.limit - 1)
        self._pending('someone@test.com')
        make_user('blocked_user', 'blocked_user@test.com')
        resp = self.client.post(self.url, {'username_email': 'blocked_user', 'role': 'member', 'space': self.space.id})
        self._assert_limit_error(resp)

    def test_api_expired_pending_invite_does_not_block_adding_existing_user(self):
        self._add_members(self.limit - 1)
        self._pending('expired@test.com', expires_at=timezone.now() - timedelta(hours=1))
        make_user('free_user', 'free_user@test.com')
        resp = self.client.post(self.url, {'username_email': 'free_user', 'role': 'member', 'space': self.space.id})
        self.assertEqual(resp.status_code, 201)

    def test_api_adding_user_who_has_their_own_pending_invite_uses_that_seat(self):
        self._add_members(self.limit - 1)
        make_user('has_invite', 'has_invite@test.com')
        self._pending('has_invite@test.com')
        resp = self.client.post(self.url, {'username_email': 'has_invite', 'role': 'member', 'space': self.space.id})
        self.assertEqual(resp.status_code, 201)

    def test_api_rejects_re_adding_existing_member_in_full_space(self):
        self._add_members(self.limit)
        role = self.space.spaceroles.exclude(member=self.admin).first()
        member = role.member
        original_role = role.role
        resp = self.client.post(self.url, {'username_email': member.username, 'role': 'admin', 'space': self.space.id})
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.data['error']['code'], 'ALREADY_SPACE_MEMBER')
        self.assertEqual(SpaceRole.objects.get(member=member, space=self.space).role, original_role)

    # new email path

    @patch('Models.spaces.api.api.send_space_invite_email')
    def test_api_rejects_new_email_invite_when_members_fill_the_space(self, mock_send):
        self._add_members(self.limit)
        resp = self.client.post(self.url, {'username_email': 'new@example.com', 'role': 'member', 'space': self.space.id})
        self._assert_limit_error(resp)
        self.assertFalse(PendingInvite.objects.filter(email='new@example.com').exists())
        mock_send.assert_not_called()

    @patch('Models.spaces.api.api.send_space_invite_email')
    def test_api_pending_invites_count_against_new_email_invites(self, mock_send):
        self._add_members(self.limit - 2)
        self._pending('first@example.com')
        resp_ok = self.client.post(self.url, {'username_email': 'second@example.com', 'role': 'member', 'space': self.space.id})
        resp_full = self.client.post(self.url, {'username_email': 'third@example.com', 'role': 'member', 'space': self.space.id})
        self.assertEqual(resp_ok.status_code, 200)
        self._assert_limit_error(resp_full)
        self.assertEqual(mock_send.call_count, 1)

    @patch('Models.spaces.api.api.send_space_invite_email')
    def test_api_reinviting_same_email_at_the_limit_is_allowed(self, mock_send):
        self._add_members(self.limit - 1)
        old = self._pending('again@example.com')
        resp = self.client.post(self.url, {'username_email': 'again@example.com', 'role': 'member', 'space': self.space.id})
        self.assertEqual(resp.status_code, 200)
        invites = PendingInvite.objects.filter(email='again@example.com', space=self.space)
        self.assertEqual(invites.count(), 1)
        self.assertNotEqual(invites.first().token, old.token)

    @patch('Models.spaces.api.api.send_space_invite_email')
    def test_api_rejected_reinvite_keeps_the_old_invite(self, mock_send):
        self._add_members(self.limit)  # already full, e.g. members joined by other means
        old = self._pending('keepme@example.com')
        resp = self.client.post(self.url, {'username_email': 'keepme@example.com', 'role': 'member', 'space': self.space.id})
        self._assert_limit_error(resp)
        self.assertTrue(PendingInvite.objects.filter(pk=old.pk).exists())
        mock_send.assert_not_called()

    # accepting invites

    def test_accept_works_with_the_seat_the_invite_was_holding(self):
        self._add_members(self.limit - 1)
        invite = self._pending('joiner@test.com')
        joiner = make_user('joiner', 'joiner@test.com')
        self.client.force_authenticate(user=joiner)
        resp = self.client.post(reverse('invite-accept'), {'token': str(invite.token)})
        self.assertEqual(resp.status_code, 201)
        self.assertEqual(self.space.spaceroles.count(), self.limit)

    def test_accept_is_rejected_when_the_space_filled_up_in_the_meantime(self):
        self._add_members(self.limit - 1)
        invite = self._pending('joiner@test.com')
        self._add_members(self.limit)  # another path took the seat after the invite was sent
        joiner = make_user('joiner', 'joiner@test.com')
        self.client.force_authenticate(user=joiner)
        resp = self.client.post(reverse('invite-accept'), {'token': str(invite.token)})
        self._assert_limit_error(resp)
        invite.refresh_from_db()
        self.assertFalse(invite.accepted)
        self.assertFalse(SpaceRole.objects.filter(member=joiner, space=self.space).exists())

    # read serializers

    def test_space_detail_exposes_members_limit(self):
        resp = self.client.get(reverse('spaces-detail', args=[self.space.id]))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data['members_limit'], self.limit)

    def test_space_list_exposes_members_limit(self):
        resp = self.client.get(reverse('spaces'))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data['results'][0]['members_limit'], self.limit)


class ExistingSpaceMemberInviteTests(TestCase):
    """Re-adding an existing member must never change their role."""

    def setUp(self):
        cache.clear()
        self.client = APIClient()
        self.admin = make_user('existing_admin', 'existing_admin@test.com')
        self.space = make_space(self.admin)
        self.member = make_user('existing_member', 'existing_member@test.com')
        self.member_role = SpaceRole.objects.create(member=self.member, space=self.space, role='member')
        self.url = reverse('spacerole-invite')

    def test_admin_re_adding_self_keeps_admin_role(self):
        self.client.force_authenticate(user=self.admin)
        resp = self.client.post(self.url, {
            'username_email': self.admin.username,
            'role': 'member',
            'space': self.space.id,
        })
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.data['error']['code'], 'ALREADY_SPACE_MEMBER')
        self.assertEqual(SpaceRole.objects.get(member=self.admin, space=self.space).role, 'admin')
        self.assertEqual(self.space.spaceroles.count(), 2)

    def test_re_adding_existing_admin_with_member_role_keeps_admin_role(self):
        self.member_role.role = 'admin'
        self.member_role.save()
        self.client.force_authenticate(user=self.admin)
        resp = self.client.post(self.url, {
            'username_email': self.member.username,
            'role': 'member',
            'space': self.space.id,
        })
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.data['error']['code'], 'ALREADY_SPACE_MEMBER')
        self.member_role.refresh_from_db()
        self.assertEqual(self.member_role.role, 'admin')

    def test_regular_member_cannot_demote_admin_through_invite_endpoint(self):
        self.client.force_authenticate(user=self.member)
        resp = self.client.post(self.url, {
            'username_email': self.admin.username,
            'role': 'member',
            'space': self.space.id,
        })
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.data['error']['code'], 'ALREADY_SPACE_MEMBER')
        self.assertEqual(SpaceRole.objects.get(member=self.admin, space=self.space).role, 'admin')

    def test_admin_can_still_promote_and_demote_via_manage_endpoint(self):
        self.client.force_authenticate(user=self.admin)
        url = reverse('spacerole-edit', args=[self.member_role.id])
        resp = self.client.patch(url, {'role': 'admin'}, format='json')
        self.assertEqual(resp.status_code, 200)
        self.member_role.refresh_from_db()
        self.assertEqual(self.member_role.role, 'admin')

        resp = self.client.patch(url, {'role': 'member'}, format='json')
        self.assertEqual(resp.status_code, 200)
        self.member_role.refresh_from_db()
        self.assertEqual(self.member_role.role, 'member')

    def test_model_rejects_creating_duplicate_space_role(self):
        with self.assertRaises(ValidationError):
            SpaceRole.objects.create(member=self.member, space=self.space, role='admin')
        self.member_role.refresh_from_db()
        self.assertEqual(self.member_role.role, 'member')


# ─── Listing and revoking pending invites ────────────────────────────────────

class PendingInviteManagementTests(TestCase):
    def setUp(self):
        cache.clear()
        self.client = APIClient()
        self.admin = make_user('inv_admin', 'inv_admin@test.com')
        self.space = make_space(self.admin)
        self.member = make_user('inv_member', 'inv_member@test.com')
        SpaceRole.objects.create(member=self.member, space=self.space, role='member')
        self.other_member = make_user('inv_member2', 'inv_member2@test.com')
        SpaceRole.objects.create(member=self.other_member, space=self.space, role='member')
        self.outsider = make_user('inv_outsider', 'inv_outsider@test.com')

    def _invite(self, email, invited_by=None, space=None, **extra):
        return PendingInvite.objects.create(
            email=email, space=space or self.space, invited_by=invited_by or self.admin, **extra
        )

    def _list_url(self, space=None):
        return reverse('space-invites-list', args=[(space or self.space).id])

    def _revoke_url(self, invite, space=None):
        return reverse('space-invite-revoke', args=[(space or self.space).id, invite.id])

    # listing

    def test_list_returns_only_valid_pending_invites_of_the_space(self):
        valid = self._invite('valid@test.com')
        self._invite('expired@test.com', expires_at=timezone.now() - timedelta(hours=1))
        self._invite('accepted@test.com', accepted=True)
        other_space = make_space(self.outsider, name='Other Space')
        self._invite('elsewhere@test.com', invited_by=self.outsider, space=other_space)

        self.client.force_authenticate(user=self.member)
        resp = self.client.get(self._list_url())

        self.assertEqual(resp.status_code, 200)
        self.assertEqual([i['id'] for i in resp.data['results']], [valid.id])

    def test_list_never_exposes_the_token(self):
        invite = self._invite('valid@test.com')
        self.client.force_authenticate(user=self.member)
        resp = self.client.get(self._list_url())
        item = resp.data['results'][0]
        self.assertNotIn('token', item)
        self.assertNotIn(str(invite.token), str(resp.data))
        self.assertEqual(item['email'], 'valid@test.com')
        self.assertEqual(item['invited_by_username'], 'inv_admin')

    def test_list_works_when_inviter_account_was_deleted(self):
        invite = self._invite('orphan@test.com')
        PendingInvite.objects.filter(pk=invite.pk).update(invited_by=None)
        self.client.force_authenticate(user=self.member)
        resp = self.client.get(self._list_url())
        self.assertEqual(resp.status_code, 200)
        self.assertIsNone(resp.data['results'][0]['invited_by_username'])

    def test_list_is_404_for_non_members(self):
        self.client.force_authenticate(user=self.outsider)
        self.assertEqual(self.client.get(self._list_url()).status_code, 404)

    def test_can_revoke_flag_depends_on_admin_or_own_invite(self):
        own = self._invite('own@test.com', invited_by=self.member)
        theirs = self._invite('theirs@test.com', invited_by=self.admin)

        self.client.force_authenticate(user=self.member)
        flags = {i['id']: i['can_revoke'] for i in self.client.get(self._list_url()).data['results']}
        self.assertEqual(flags, {own.id: True, theirs.id: False})

        self.client.force_authenticate(user=self.admin)
        flags = {i['id']: i['can_revoke'] for i in self.client.get(self._list_url()).data['results']}
        self.assertEqual(flags, {own.id: True, theirs.id: True})

    # revoking

    def test_admin_can_revoke_any_pending_invite(self):
        invite = self._invite('theirs@test.com', invited_by=self.member)
        self.client.force_authenticate(user=self.admin)
        resp = self.client.delete(self._revoke_url(invite))
        self.assertEqual(resp.status_code, 204)
        self.assertFalse(PendingInvite.objects.filter(pk=invite.pk).exists())

    def test_member_can_revoke_their_own_invite(self):
        invite = self._invite('mine@test.com', invited_by=self.member)
        self.client.force_authenticate(user=self.member)
        resp = self.client.delete(self._revoke_url(invite))
        self.assertEqual(resp.status_code, 204)
        self.assertFalse(PendingInvite.objects.filter(pk=invite.pk).exists())

    def test_member_cannot_revoke_someone_elses_invite(self):
        invite = self._invite('theirs@test.com', invited_by=self.admin)
        self.client.force_authenticate(user=self.other_member)
        resp = self.client.delete(self._revoke_url(invite))
        self.assertEqual(resp.status_code, 403)
        self.assertTrue(PendingInvite.objects.filter(pk=invite.pk).exists())

    def test_non_member_gets_404_and_invite_survives(self):
        invite = self._invite('theirs@test.com')
        self.client.force_authenticate(user=self.outsider)
        resp = self.client.delete(self._revoke_url(invite))
        self.assertEqual(resp.status_code, 404)
        self.assertTrue(PendingInvite.objects.filter(pk=invite.pk).exists())

    def test_accepted_invites_cannot_be_revoked(self):
        invite = self._invite('done@test.com', accepted=True)
        self.client.force_authenticate(user=self.admin)
        resp = self.client.delete(self._revoke_url(invite))
        self.assertEqual(resp.status_code, 404)
        self.assertTrue(PendingInvite.objects.filter(pk=invite.pk).exists())

    def test_expired_unaccepted_invite_can_be_revoked(self):
        invite = self._invite('old@test.com', expires_at=timezone.now() - timedelta(hours=1))
        self.client.force_authenticate(user=self.admin)
        self.assertEqual(self.client.delete(self._revoke_url(invite)).status_code, 204)

    def test_invite_of_another_space_cannot_be_revoked_through_this_space(self):
        other_space = make_space(self.outsider, name='Other Space')
        invite = self._invite('elsewhere@test.com', invited_by=self.outsider, space=other_space)
        self.client.force_authenticate(user=self.admin)
        resp = self.client.delete(self._revoke_url(invite))  # url points at self.space
        self.assertEqual(resp.status_code, 404)
        self.assertTrue(PendingInvite.objects.filter(pk=invite.pk).exists())

    def test_revoked_invite_link_stops_working(self):
        invite = self._invite('gone@test.com')
        token = str(invite.token)
        self.client.force_authenticate(user=self.admin)
        self.client.delete(self._revoke_url(invite))

        joiner = make_user('gone_joiner', 'gone@test.com')
        self.client.force_authenticate(user=joiner)
        self.assertEqual(self.client.post(reverse('invite-accept'), {'token': token}).status_code, 404)
        self.assertEqual(self.client.get(reverse('invite-details'), {'token': token}).status_code, 404)
        self.assertFalse(SpaceRole.objects.filter(member=joiner, space=self.space).exists())

    def test_revoking_frees_a_seat_in_a_full_space(self):
        # members: admin, member, other_member -> fill up to the limit with pending invites
        invites = [
            self._invite(f'p{i}@test.com')
            for i in range(self.space.member_limit - self.space.spaceroles.count())
        ]
        self.assertTrue(self.space.is_full(include_pending_invites=True))
        self.client.force_authenticate(user=self.admin)
        with patch('Models.spaces.api.api.send_space_invite_email'):
            blocked = self.client.post(reverse('spacerole-invite'), {'username_email': 'late@example.com', 'role': 'member', 'space': self.space.id})
            self.assertEqual(blocked.status_code, 400)
            self.assertEqual(self.client.delete(self._revoke_url(invites[0])).status_code, 204)
            allowed = self.client.post(reverse('spacerole-invite'), {'username_email': 'late@example.com', 'role': 'member', 'space': self.space.id})
            self.assertEqual(allowed.status_code, 200)


# ─── Concurrency (needs a DB with real row locks, i.e. Postgres) ─────────────

@skipUnlessDBFeature('has_select_for_update')
class SpaceMemberLimitConcurrencyTests(TransactionTestCase):
    def test_simultaneous_additions_cannot_exceed_the_limit(self):
        admin = make_user('race_admin', 'race_admin@test.com')
        space = make_space(admin)
        for i in range(MAX_MEMBERS_PER_SPACE_FREE_TIER - 2):  # leaves exactly one free seat
            SpaceRole.objects.create(member=make_user(f'race_fill{i}', f'race_fill{i}@test.com'), space=space, role='member')
        racers = [make_user(f'racer{i}', f'racer{i}@test.com') for i in range(4)]

        barrier = Barrier(len(racers))
        outcomes = []

        def add_member(user):
            try:
                barrier.wait()
                SpaceRole.objects.create(member=user, space=space, role='member')
                outcomes.append('added')
            except ValidationError as error:
                outcomes.append('rejected' if is_member_limit_error(error) else f'other: {error}')
            finally:
                connection.close()

        threads = [Thread(target=add_member, args=(user,)) for user in racers]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        self.assertEqual(sorted(outcomes), ['added', 'rejected', 'rejected', 'rejected'])
        self.assertEqual(space.spaceroles.count(), MAX_MEMBERS_PER_SPACE_FREE_TIER)


# ─── Invite rate limit ───────────────────────────────────────────────────────

class InviteRateLimitTests(TestCase):
    def test_exceeding_the_invite_rate_limit_returns_a_structured_429(self):
        admin = make_user('rate_admin', 'rate_admin@test.com')
        space = make_space(admin)
        client = APIClient()
        client.force_authenticate(user=admin)
        url = reverse('spacerole-invite')
        payload = {'username_email': 'nobody_here', 'role': 'member', 'space': space.id}

        for _ in range(10):
            self.assertEqual(client.post(url, payload).status_code, 400)  # unknown user, still counts

        resp = client.post(url, payload)
        self.assertEqual(resp.status_code, 429)
        self.assertEqual(resp.data['error']['code'], 'RATE_LIMIT_EXCEEDED')
        self.assertEqual(resp.data['error']['meta']['limit'], 10)


class MemberEmailPrivacyTests(TestCase):
    """Members of a space must never receive each other's email address."""

    def setUp(self):
        cache.clear()
        self.admin = make_user('priv_admin', 'priv_admin@test.com')
        self.member = make_user('priv_member', 'priv_member@test.com')
        self.space = make_space(self.admin)
        SpaceRole.objects.create(member=self.member, space=self.space, role='member')
        habit = RecurrentHabit.objects.create(owner=self.admin, title='Shared habit', times=3, time_frame='W')
        habit.spaces.add(self.space)
        self.client = APIClient()
        self.client.force_authenticate(user=self.member)

    def test_space_habits_are_listed(self):
        response = self.client.get(reverse('spaces-habits-list', args=[self.space.id]))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['count'], 1)
        self.assertEqual([habit['title'] for habit in response.data['results']], ['Shared habit'])

    def test_no_space_endpoint_returns_another_members_email(self):
        urls = [
            reverse('spaces'),
            reverse('spaces-detail', args=[self.space.id]),
            reverse('spaces-detail-simple', args=[self.space.id]),
            reverse('space-users-list', args=[self.space.id]),
            reverse('spaceroles-list', args=[self.space.id]),
            reverse('spaces-habits-list', args=[self.space.id]),
            reverse('calendar-checkmark-list', args=[self.space.id]),
            reverse('space-invites-list', args=[self.space.id]),
        ]
        for url in urls:
            with self.subTest(url=url):
                response = self.client.get(url)

                self.assertEqual(response.status_code, 200)
                self.assertNotIn(self.admin.email, response.content.decode())
