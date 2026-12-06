"""
Creation of the Django user of a Firebase account that has none yet.

A guest is only a Firebase session until they commit to an identity by choosing a username. That is the
one moment their Django user row is created, so abandoned sessions (closed app, "log in" instead, sign
out, deleted account...) never leave a row behind.
"""
import logging

from django.db import IntegrityError, transaction
from rest_framework import serializers

from firebase.authentication import FirebaseAuthentication
from Models.users.api.serializers import UsernameRulesMixin, case_insensitive_username_validators
from Models.users.models import User

logger = logging.getLogger(__name__)


class ChosenUsernameSerializer(UsernameRulesMixin, serializers.Serializer):
    """Same rules as editing a username: format, no reserved prefix, unique ignoring case."""
    username = serializers.CharField(validators=case_insensitive_username_validators())


def create_profile(decoded_token: dict, raw_username) -> User:
    """
    Creates (and returns) the Django user for the Firebase account of ``decoded_token`` with the chosen
    username. Nothing is persisted if the username is invalid or taken, or the Firebase account is gone.

    If the user already exists (e.g. the same request sent twice) the existing user is returned and its
    username is set to the chosen one.

    Raises rest_framework ValidationError / AuthenticationFailed, ready to be returned as 400 / 401.
    """
    if not raw_username:
        raise serializers.ValidationError({'username': ['Choose a username to continue.']})
    serializer = ChosenUsernameSerializer(data={'username': raw_username})
    serializer.is_valid(raise_exception=True)
    username = serializer.validated_data['username']

    email = decoded_token.get('email')
    if email and User.objects.filter(email__iexact=email).exclude(firebase_uid=decoded_token['uid']).exists():
        raise serializers.ValidationError({'email': ['An account with this email already exists.']})

    try:
        with transaction.atomic():
            user = FirebaseAuthentication._get_or_create_user(
                decoded_token, before_create=FirebaseAuthentication._ensure_firebase_user_exists
            )
            if user.username != username:
                user.username = username
                user._history_user = user  # see FirebaseAuthentication._get_or_create_user
                user.save(update_fields=['username', 'updated_at'])
    except IntegrityError:
        # Someone took the username between the check above and the save.
        raise serializers.ValidationError({'username': ['A user with that username already exists.']})

    return user
