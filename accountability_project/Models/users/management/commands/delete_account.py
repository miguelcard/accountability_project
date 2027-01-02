"""
Carries out a deletion request received by email (see the app's /delete-account page).

Before running it with --delete, make sure the request really comes from the account owner:
it should be sent from the account's email address.
"""
from django.core.management.base import BaseCommand, CommandError
from firebase_admin import auth as firebase_auth
from firebase_admin.exceptions import FirebaseError

from Models.spaces.models import PendingInvite
from Models.users.account_deletion import delete_account, delete_firebase_user, delete_invites_to
from Models.users.models import User


class Command(BaseCommand):
    help = 'Delete the account belonging to a username or email address. Dry run unless --delete is given.'

    def add_arguments(self, parser):
        parser.add_argument('identifier', help='Username or email address of the account.')
        parser.add_argument('--delete', action='store_true', help='Actually delete. Without it the command only reports.')

    def handle(self, *args, **options):
        identifier = options['identifier'].strip()
        is_email = '@' in identifier
        lookup = {'email__iexact': identifier} if is_email else {'username__iexact': identifier}
        user = User.objects.filter(**lookup).first()

        firebase_uid = None
        if user is None and is_email:
            firebase_uid = self._firebase_uid_for(identifier)
            user = User.objects.filter(firebase_uid=firebase_uid).first() if firebase_uid else None

        if user is not None:
            self._delete_user(user, options['delete'])
        elif is_email:
            self._delete_without_user(identifier, firebase_uid, options['delete'])
        else:
            raise CommandError(f'No user with the username "{identifier}".')

    def _delete_user(self, user, delete):
        spaces = list(user.user_spaces.all())
        alone_in = sum(1 for space in spaces if space.members.count() == 1)
        self.stdout.write(
            f'User id={user.id} username={user.username} email={user.email}\n'
            f'  habits: {user.habits.count()}\n'
            f'  spaces: {len(spaces)} ({alone_in} with no other member, which will be deleted)'
        )
        if not delete:
            self.stdout.write(self.style.WARNING('Dry run: nothing was changed. Pass --delete to delete this account.'))
            return

        try:
            delete_account(user)
        except FirebaseError as error:
            raise CommandError(f'Firebase could not delete the account, so nothing was changed: {error}')
        self.stdout.write(self.style.SUCCESS('Account deleted.'))

    def _delete_without_user(self, email, firebase_uid, delete):
        """Someone who never chose a username: only a Firebase account and/or invitations hold their email."""
        invites = PendingInvite.objects.filter(email__iexact=email).count()
        if not firebase_uid and not invites:
            raise CommandError(f'Nothing found for "{email}".')

        self.stdout.write(
            f'No user in this database has that email.\n'
            f'  Firebase account: {"yes" if firebase_uid else "no"}\n'
            f'  invitations: {invites}'
        )
        if not delete:
            self.stdout.write(self.style.WARNING('Dry run: nothing was changed. Pass --delete to delete these.'))
            return

        if firebase_uid:
            try:
                delete_firebase_user(firebase_uid)
            except FirebaseError as error:
                raise CommandError(f'Firebase could not delete the account, so nothing was changed: {error}')
        delete_invites_to(email)
        self.stdout.write(self.style.SUCCESS('Deleted.'))

    @staticmethod
    def _firebase_uid_for(email):
        try:
            return firebase_auth.get_user_by_email(email).uid
        except firebase_auth.UserNotFoundError:
            return None
