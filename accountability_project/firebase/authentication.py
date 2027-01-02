"""
DRF authentication backend that verifies Firebase ID tokens.

Usage — set as a DEFAULT_AUTHENTICATION_CLASSES entry in settings.py:

    REST_FRAMEWORK = {
        'DEFAULT_AUTHENTICATION_CLASSES': [
            'firebase.authentication.FirebaseAuthentication',
        ],
        ...
    }

Every incoming request with an ``Authorization: Bearer <firebase_id_token>``
header will be verified against Firebase.  If the token is valid and the
Firebase account already has a Django ``User`` it is returned.

A Firebase account that has NO Django user yet (a guest who has not chosen a username) does not
get one created here. Such a request is only let through, as an unsaved "provisional" user, to
views that opt in with ``allow_provisional_user = True`` (reading the profile state, choosing a
username, the invite signup flow). Every other view answers 403 ``USERNAME_REQUIRED``. The row is
created only when the person commits to an identity, see ``Models.users.profile.create_profile``.
"""

import logging

from django.conf import settings
from django.db import IntegrityError, transaction
from firebase_admin import auth as firebase_auth
from rest_framework import exceptions
from rest_framework.authentication import BaseAuthentication

from Models.users.models import User

logger = logging.getLogger(__name__)

USERNAME_REQUIRED_CODE = 'USERNAME_REQUIRED'
ACCOUNT_SUSPENDED_CODE = 'ACCOUNT_SUSPENDED'


def username_required_error() -> exceptions.PermissionDenied:
    """403 for a guest that has no profile yet, same body shape as the other structured errors."""
    return exceptions.PermissionDenied({
        'detail': 'Choose a username to continue.',
        'error': {'code': USERNAME_REQUIRED_CODE},
    })


class FirebaseAuthentication(BaseAuthentication):
    """Authenticate requests using a Firebase ID token (Bearer token)."""

    keyword = "Bearer"

    # ------------------------------------------------------------------ #
    #  Main entry-point called by DRF on every request
    # ------------------------------------------------------------------ #
    def authenticate(self, request):
        auth_header = request.META.get("HTTP_AUTHORIZATION")
        if not auth_header:
            return None  # No credentials provided — let other backends try or deny.

        parts = auth_header.split()

        if len(parts) != 2 or parts[0] != self.keyword:
            return None  # Not a Bearer token — skip.

        id_token = parts[1]

        # ---------- verify the Firebase token ---------- #
        try:
            decoded_token = firebase_auth.verify_id_token(
                id_token, clock_skew_seconds=settings.FIREBASE_TOKEN_CLOCK_SKEW_SECONDS
            )
        except firebase_auth.ExpiredIdTokenError:
            raise exceptions.AuthenticationFailed("Firebase token has expired.")
        except firebase_auth.RevokedIdTokenError:
            raise exceptions.AuthenticationFailed("Firebase token has been revoked.")
        except firebase_auth.InvalidIdTokenError as exc:
            logger.warning("Invalid Firebase token: %s", exc)
            raise exceptions.AuthenticationFailed("Invalid Firebase token.")
        except Exception as exc:
            logger.exception("Unexpected error verifying Firebase token")
            raise exceptions.AuthenticationFailed(f"Firebase token verification failed: {exc}")

        firebase_uid = decoded_token.get("uid")
        if not firebase_uid:
            raise exceptions.AuthenticationFailed("Firebase token missing uid claim.")

        # ---------- find the Django user ---------- #
        user = self._get_existing_user(decoded_token)

        if user is None:
            # A guest without a profile: never create the row here, it is created when they choose a
            # username. Only views that opt in may be reached with this unsaved placeholder user.
            view = (getattr(request, "parser_context", None) or {}).get("view")
            if not getattr(view, "allow_provisional_user", False):
                raise username_required_error()
            user = self._new_user_from_token(decoded_token)
        elif not user.is_active:
            # Set in the Django admin by a moderator
            raise exceptions.PermissionDenied({
                'detail': 'This account has been suspended.',
                'error': {'code': ACCOUNT_SUSPENDED_CODE},
            })

        # Return (user, auth_info) — DRF stores auth_info in request.auth
        return (user, decoded_token)

    # ------------------------------------------------------------------ #
    #  User resolution
    # ------------------------------------------------------------------ #
    @staticmethod
    def _ensure_firebase_user_exists(firebase_uid: str) -> None:
        """
        Refuses to create a Django user for a Firebase account that no longer exists.

        A Firebase ID token stays valid for up to an hour after its account is deleted. Without this
        check, a request still carrying such a token right after "delete my account" could create a
        brand-new Django user (with the deleted email) for it, resurrecting the account.
        Only runs when a user is about to be created, so it does not add a Firebase call to every request.
        """
        try:
            firebase_auth.get_user(firebase_uid)
        except firebase_auth.UserNotFoundError:
            logger.warning("Refusing to create a user for deleted Firebase uid=%s", firebase_uid)
            raise exceptions.AuthenticationFailed("This account no longer exists.")
        except Exception:
            # Firebase unreachable or erroring: do not lock new users out because of it.
            logger.warning(
                "Could not check that Firebase uid=%s still exists; allowing the request",
                firebase_uid,
                exc_info=True,
            )

    @staticmethod
    def _get_existing_user(decoded_token: dict):
        """
        Find the existing Django user of a Firebase uid, or None.

        If this was an anonymous user who has since linked an email/password account, the new email is
        synced and the anonymous flag cleared, so the Django user reflects the upgrade transparently on
        the very next request.
        """
        firebase_uid: str = decoded_token["uid"]

        try:
            user = User.objects.get(firebase_uid=firebase_uid)
        except User.DoesNotExist:
            return None

        if user.is_anonymous_firebase_user:
            sign_in_provider = decoded_token.get("firebase", {}).get("sign_in_provider", "")
            new_email = decoded_token.get("email", "")
            if sign_in_provider != "anonymous" and new_email:
                user.email = new_email
                user.is_anonymous_firebase_user = False
                try:
                    # Wrapped in its own savepoint so an IntegrityError (email already
                    # taken) only rolls back this save, not any outer transaction the
                    # caller might be running in (e.g. if ATOMIC_REQUESTS is ever enabled).
                    with transaction.atomic():
                        user.save(update_fields=["email", "is_anonymous_firebase_user", "updated_at"])
                    logger.info(
                        "Upgraded anonymous user id=%s to email account (email=%s)",
                        user.pk,
                        new_email,
                    )
                except IntegrityError:
                    # Another Django user already owns this email (e.g. a previous
                    # registration). Revert the in-memory changes so the returned
                    # object reflects the real (unchanged) DB state, log, and continue —
                    # the user stays anonymous on the Django side until the conflict is resolved.
                    user.email = User.objects.get(pk=user.pk).email
                    user.is_anonymous_firebase_user = True
                    logger.warning(
                        "Could not upgrade anonymous user id=%s to email=%s: "
                        "email already belongs to another account.",
                        user.pk,
                        new_email,
                    )
        return user

    @staticmethod
    def _new_user_from_token(decoded_token: dict) -> User:
        """
        Builds, WITHOUT saving, the Django user that matches a Firebase token: placeholder username
        (anonymous users have none yet), the token's email (or a placeholder one for anonymous users)
        and no usable password, since these users authenticate via Firebase.
        """
        firebase_uid: str = decoded_token["uid"]
        email = decoded_token.get("email", "")
        is_anonymous = decoded_token.get("firebase", {}).get("sign_in_provider") == "anonymous"

        user = User(
            firebase_uid=firebase_uid,
            username=f"fb_{firebase_uid[:20].lower()}",  # deterministic, unique-enough
            email=email or f"{firebase_uid}@anonymous.firebase",
            is_anonymous_firebase_user=is_anonymous,
        )
        user.set_unusable_password()
        return user

    @staticmethod
    def _get_or_create_user(decoded_token: dict, before_create=None) -> User:
        """
        Find an existing user by ``firebase_uid``, or create and SAVE one.

        Request authentication no longer calls this (it does not create users); it is the
        persistence step used when a guest chooses a username (``Models.users.profile.create_profile``).

        ``before_create`` is an optional callable run with the firebase uid right before a NEW user
        is created. It may raise to refuse the creation.
        """
        firebase_uid: str = decoded_token["uid"]

        user = FirebaseAuthentication._get_existing_user(decoded_token)
        if user is not None:
            return user

        if before_create is not None:
            before_create(firebase_uid)

        user = FirebaseAuthentication._new_user_from_token(decoded_token)
        # The user is the author of their own creation. Without this, simple_history would record the
        # request user, which for a guest is the unsaved placeholder and cannot be referenced.
        user._history_user = user
        try:
            # Own savepoint, so a lost race below does not poison an outer transaction.
            with transaction.atomic():
                user.save()
        except IntegrityError:
            # A double submit fired two requests at once; another one won the race and already
            # created this Firebase user. Use that row instead of failing with a 500.
            existing = User.objects.filter(firebase_uid=firebase_uid).first()
            if existing is None:
                raise
            return existing

        logger.info(
            "Created user id=%s for firebase_uid=%s (anonymous=%s)",
            user.pk,
            firebase_uid,
            user.is_anonymous_firebase_user,
        )
        return user
