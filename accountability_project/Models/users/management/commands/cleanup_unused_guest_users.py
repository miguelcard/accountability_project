"""
Management command: cleanup_unused_guest_users

Deletes the Django users of guest sessions that never did anything: anonymous, still holding the
placeholder `fb_...` username, with no spaces, habits or XP, and created more than --older-than-days ago.

New guests no longer get a row until they choose a username, so this only clears rows created before that
change. Deleting such a row is harmless: if the person is still around, they are simply asked for a
username again and get a fresh row.

Only the Django rows are touched. The anonymous accounts themselves live in Firebase Authentication,
see the README for cleaning those up.

Use --dry-run to preview.
"""

import logging
from datetime import timedelta

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from Models.users.models import User

logger = logging.getLogger(__name__)

DEFAULT_RETENTION_DAYS = 7


def unused_guest_users(older_than_days):
    cutoff = timezone.now() - timedelta(days=older_than_days)
    return User.objects.filter(
        is_anonymous_firebase_user=True,
        username__startswith='fb_',
        created_at__lt=cutoff,
        spaceroles__isnull=True,
        owned_spaces__isnull=True,
        habits__isnull=True,
        xp_ledger__isnull=True,
        is_staff=False,
        is_superuser=False,
    ).distinct()


class Command(BaseCommand):
    help = (
        'Delete anonymous guest users that never chose a username and have no spaces, habits or XP, '
        f'created more than --older-than-days days ago (default: {DEFAULT_RETENTION_DAYS}).'
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--older-than-days',
            type=int,
            default=DEFAULT_RETENTION_DAYS,
            help='Only delete guests created more than this many days ago (default: %(default)s).',
        )
        parser.add_argument(
            '--dry-run',
            action='store_true',
            help='Report how many guest users would be deleted without modifying the database.',
        )

    def handle(self, *args, **options):
        older_than_days = options['older_than_days']
        if older_than_days < 0:
            raise CommandError('--older-than-days must be 0 or greater.')

        guests = unused_guest_users(older_than_days)

        if options['dry_run']:
            self.stdout.write(self.style.WARNING(
                f'Dry run: {guests.count()} unused guest user(s) would be deleted.'
            ))
            return

        deleted = 0
        for user in guests:
            user.delete()
            deleted += 1
        logger.info('cleanup_unused_guest_users deleted %d guest user(s) (older_than_days=%d)', deleted, older_than_days)
        self.stdout.write(self.style.SUCCESS(f'Deleted {deleted} unused guest user(s).'))
