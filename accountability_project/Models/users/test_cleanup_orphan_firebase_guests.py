from io import StringIO
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase
from django.utils import timezone

from Models.users.models import User

COMMAND = 'Models.users.management.commands.cleanup_orphan_firebase_guests'
DAY_MS = 24 * 60 * 60 * 1000


def ms_ago(days):
    return int(timezone.now().timestamp() * 1000) - days * DAY_MS


def record(uid, days_inactive, providers=(), email=None, phone=None, refreshed_days=None):
    return SimpleNamespace(
        uid=uid,
        provider_data=list(providers),
        email=email,
        phone_number=phone,
        user_metadata=SimpleNamespace(
            creation_timestamp=ms_ago(days_inactive),
            last_sign_in_timestamp=ms_ago(days_inactive),
            last_refresh_timestamp=ms_ago(refreshed_days) if refreshed_days is not None else None,
        ),
    )


class CleanupOrphanFirebaseGuestsTests(TestCase):
    def setUp(self):
        User.objects.create(username='someone', email='s@test.com', firebase_uid='uid_known')  # DB is not empty
        patcher = patch(f'{COMMAND}.firebase_auth')
        self.firebase = patcher.start()
        self.addCleanup(patcher.stop)
        self.firebase.delete_users.side_effect = lambda uids: SimpleNamespace(success_count=len(uids), failure_count=0)

    def _firebase_has(self, *records):
        self.firebase.list_users.return_value.iterate_all.return_value = iter(records)

    def _run(self, *args):
        out = StringIO()
        call_command('cleanup_orphan_firebase_guests', *args, stdout=out)
        return out.getvalue()

    def test_dry_run_is_the_default_and_deletes_nothing(self):
        self._firebase_has(record('orphan', days_inactive=90))
        out = self._run()
        self.firebase.delete_users.assert_not_called()
        self.assertIn('Dry run: 1 orphan anonymous Firebase account(s) would be deleted', out)

    def test_deletes_inactive_guests_that_never_became_a_user(self):
        self._firebase_has(record('orphan', days_inactive=90))
        out = self._run('--delete')
        self.firebase.delete_users.assert_called_once_with(['orphan'])
        self.assertIn('Deleted 1 orphan anonymous Firebase account(s)', out)

    def test_never_deletes_a_guest_that_has_a_user_here(self):
        self._firebase_has(record('uid_known', days_inactive=400))
        self._run('--delete')
        self.firebase.delete_users.assert_not_called()

    def test_never_deletes_accounts_with_a_provider_email_or_phone(self):
        self._firebase_has(
            record('registered', 400, providers=[object()]),
            record('has_email', 400, email='a@b.com'),
            record('has_phone', 400, phone='+1555'),
        )
        self._run('--delete')
        self.firebase.delete_users.assert_not_called()

    def test_keeps_recently_active_guests_even_if_created_long_ago(self):
        self._firebase_has(
            record('new', days_inactive=2),
            record('old_but_active', days_inactive=200, refreshed_days=1),
        )
        self._run('--delete')
        self.firebase.delete_users.assert_not_called()

    def test_custom_retention_window(self):
        self._firebase_has(record('three_days', days_inactive=3))
        self._run('--delete', '--older-than-days', '2')
        self.firebase.delete_users.assert_called_once_with(['three_days'])

    def test_deletes_in_batches_of_a_thousand(self):
        self._firebase_has(*[record(f'orphan{i}', 90) for i in range(2500)])
        self._run('--delete')
        self.assertEqual([len(call.args[0]) for call in self.firebase.delete_users.call_args_list], [1000, 1000, 500])

    def test_refuses_to_run_against_a_database_without_users(self):
        User.objects.all().delete()
        self._firebase_has(record('orphan', 90))
        with self.assertRaises(CommandError):
            self._run('--delete')
        self.firebase.delete_users.assert_not_called()

    def test_negative_retention_is_rejected(self):
        with self.assertRaises(CommandError):
            self._run('--older-than-days', '-1')
