from datetime import timedelta
from io import StringIO

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase
from django.utils import timezone

from Models.spaces.models import Space, SpaceRole
from Models.users.models import User


def make_guest(uid, days_old, username=None, anonymous=True, email=None):
    user = User.objects.create(
        username=username or f'fb_{uid}',
        email=email or f'{uid}@anonymous.firebase',
        firebase_uid=uid,
        is_anonymous_firebase_user=anonymous,
    )
    User.objects.filter(pk=user.pk).update(created_at=timezone.now() - timedelta(days=days_old))
    return user


class CleanupUnusedGuestUsersTests(TestCase):
    def _run(self, *args):
        out = StringIO()
        call_command('cleanup_unused_guest_users', *args, stdout=out)
        return out.getvalue()

    def test_deletes_old_guests_that_never_did_anything(self):
        old = make_guest('old', days_old=30)
        out = self._run()
        self.assertFalse(User.objects.filter(pk=old.pk).exists())
        self.assertIn('Deleted 1 unused guest user(s).', out)

    def test_keeps_recent_guests(self):
        recent = make_guest('recent', days_old=1)
        self._run()
        self.assertTrue(User.objects.filter(pk=recent.pk).exists())

    def test_keeps_guests_that_belong_to_a_space(self):
        member = make_guest('member', days_old=30)
        host = make_guest('host', days_old=30, username='host')
        space = Space.objects.create(creator=host, name='Crew')
        SpaceRole.objects.create(member=host, space=space, role='admin')
        SpaceRole.objects.create(member=member, space=space, role='member')

        self._run()

        self.assertTrue(User.objects.filter(pk=member.pk).exists())

    def test_keeps_guests_that_own_a_space(self):
        owner = make_guest('owner', days_old=30)
        Space.objects.create(creator=owner, name='Mine')
        self._run()
        self.assertTrue(User.objects.filter(pk=owner.pk).exists())

    def test_keeps_users_who_chose_a_username(self):
        chosen = make_guest('chosen', days_old=30, username='miggy')
        self._run()
        self.assertTrue(User.objects.filter(pk=chosen.pk).exists())

    def test_keeps_registered_accounts_even_with_a_placeholder_username(self):
        registered = make_guest('registered', days_old=30, anonymous=False, email='reg@test.com')
        self._run()
        self.assertTrue(User.objects.filter(pk=registered.pk).exists())

    def test_dry_run_deletes_nothing(self):
        old = make_guest('old', days_old=30)
        out = self._run('--dry-run')
        self.assertTrue(User.objects.filter(pk=old.pk).exists())
        self.assertIn('Dry run: 1 unused guest user(s) would be deleted.', out)

    def test_custom_retention_window(self):
        three_days = make_guest('three', days_old=3)
        self._run('--older-than-days', '2')
        self.assertFalse(User.objects.filter(pk=three_days.pk).exists())

    def test_negative_retention_is_rejected(self):
        with self.assertRaises(CommandError):
            self._run('--older-than-days', '-1')
