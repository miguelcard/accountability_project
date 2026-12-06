"""
Management command: cleanup_orphan_firebase_guests

Deletes anonymous Firebase accounts that never became a user here: no Django user has their uid (the person
never chose a username) and they have not been active for --older-than-days.

Why this instead of Firebase's own "automatic clean-up" setting: that setting deletes EVERY anonymous account
older than 30 days, including guests who chose a username and have spaces, habits and XP, which would orphan
their data. This command only touches guests that hold no data here.

DRY RUN BY DEFAULT: nothing is deleted unless --delete is passed. It also refuses to run when the database has
no users at all, since pointed at an empty / wrong database every guest would look like an orphan.
"""

import logging
from datetime import timedelta

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone
from firebase_admin import auth as firebase_auth

from Models.users.models import User

logger = logging.getLogger(__name__)

DEFAULT_RETENTION_DAYS = 30
FIREBASE_DELETE_BATCH_SIZE = 1000  # the most Firebase accepts per delete_users call


def is_anonymous_guest(record) -> bool:
    """Anonymous Firebase accounts have no sign-in provider, email or phone."""
    return not record.provider_data and not record.email and not record.phone_number


def last_activity_ms(record) -> int:
    """Latest of creation / sign-in / token refresh, in ms since the epoch (0 if Firebase gives none)."""
    meta = record.user_metadata
    stamps = [meta.creation_timestamp, meta.last_sign_in_timestamp, getattr(meta, 'last_refresh_timestamp', None)]
    return max((s for s in stamps if s), default=0)


def find_orphan_guest_uids(older_than_days):
    cutoff_ms = int((timezone.now() - timedelta(days=older_than_days)).timestamp() * 1000)
    known_uids = set(User.objects.exclude(firebase_uid__isnull=True).values_list('firebase_uid', flat=True))
    return [
        record.uid
        for record in firebase_auth.list_users().iterate_all()
        if is_anonymous_guest(record) and record.uid not in known_uids and last_activity_ms(record) < cutoff_ms
    ]


class Command(BaseCommand):
    help = (
        'Delete anonymous Firebase accounts that never became a user here and were inactive for '
        f'--older-than-days days (default: {DEFAULT_RETENTION_DAYS}). Dry run unless --delete is given.'
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--older-than-days',
            type=int,
            default=DEFAULT_RETENTION_DAYS,
            help='Only consider guests inactive for more than this many days (default: %(default)s).',
        )
        parser.add_argument(
            '--delete',
            action='store_true',
            help='Actually delete the accounts from Firebase. Without it the command only reports.',
        )

    def handle(self, *args, **options):
        older_than_days = options['older_than_days']
        if older_than_days < 0:
            raise CommandError('--older-than-days must be 0 or greater.')
        if not User.objects.exists():
            raise CommandError('The database has no users: refusing to run, every guest would look like an orphan.')

        uids = find_orphan_guest_uids(older_than_days)

        if not options['delete']:
            self.stdout.write(self.style.WARNING(
                f'Dry run: {len(uids)} orphan anonymous Firebase account(s) would be deleted. Pass --delete to do it.'
            ))
            return

        deleted = failed = 0
        for start in range(0, len(uids), FIREBASE_DELETE_BATCH_SIZE):
            result = firebase_auth.delete_users(uids[start:start + FIREBASE_DELETE_BATCH_SIZE])
            deleted += result.success_count
            failed += result.failure_count
        logger.info('cleanup_orphan_firebase_guests deleted %d, failed %d (older_than_days=%d)', deleted, failed, older_than_days)
        self.stdout.write(self.style.SUCCESS(f'Deleted {deleted} orphan anonymous Firebase account(s) ({failed} failed).'))
