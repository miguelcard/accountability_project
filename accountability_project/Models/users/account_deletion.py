"""
Account deletion, shared by DELETE /api/v1/user/ and the delete_account command.
"""
import logging

from django.db import transaction
from firebase_admin import auth as firebase_auth

from Models.spaces.api.api import SpaceRoleCleanupMixin
from Models.spaces.models import PendingInvite, SpaceRole

logger = logging.getLogger(__name__)


def delete_account(user):
    """
    Deletes the user and their personal data, all or nothing.

    They leave every space as if they left it manually (admin promotion, creator transfer,
    empty-space removal, their habits in those spaces are deleted). The Firebase user is deleted
    last, inside the transaction: if Firebase fails (FirebaseError) everything is rolled back.
    """
    email = user.email
    firebase_uid = user.firebase_uid
    with transaction.atomic():
        cleanup = SpaceRoleCleanupMixin()
        for space_role in list(SpaceRole.objects.filter(member=user).select_related('space')):
            cleanup.cleanup_space_role(space_role, delete_habits=True)
        delete_invites_to(email)
        user.delete()
        if firebase_uid:
            delete_firebase_user(firebase_uid)


def delete_invites_to(email):
    """Removes every invitation addressed to this email, accepted ones included: they hold the address."""
    if email:
        PendingInvite.objects.filter(email__iexact=email).delete()


def delete_firebase_user(firebase_uid):
    try:
        firebase_auth.delete_user(firebase_uid)
    except firebase_auth.UserNotFoundError:
        # Already gone from Firebase, which is the state we want.
        logger.warning('Firebase user %s was already deleted', firebase_uid)
