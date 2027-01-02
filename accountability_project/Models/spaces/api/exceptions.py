from rest_framework import status
from rest_framework.exceptions import APIException

from Models.spaces.models import SPACE_MEMBER_LIMIT_REACHED_CODE


SPACE_MEMBER_ALREADY_EXISTS_CODE = 'ALREADY_SPACE_MEMBER'
USER_CANNOT_BE_ADDED_CODE = 'USER_CANNOT_BE_ADDED'


class SpaceMemberAlreadyExists(APIException):
    """The user is already a member of this space; adding them again must not change their role."""
    status_code = status.HTTP_400_BAD_REQUEST
    default_code = 'space_member_already_exists'

    def __init__(self):
        self.detail = {
            'detail': 'User is already a member of this space.',
            'error': {
                'code': SPACE_MEMBER_ALREADY_EXISTS_CODE,
            },
        }


class SpaceMemberLimitReached(APIException):
    """
    The space has no free seats left. Same body shape as the RATE_LIMIT_EXCEEDED response so the
    frontend can key off error.code (e.g. to show an upgrade prompt) and read the limit from error.meta.
    """
    status_code = status.HTTP_400_BAD_REQUEST
    default_code = 'space_member_limit_reached'

    def __init__(self, limit):
        self.detail = {
            'detail': (
                f'This space has reached the maximum of {limit} members on the free tier. '
                f'No more people can be added or invited.'
            ),
            'error': {
                'code': SPACE_MEMBER_LIMIT_REACHED_CODE,
                'meta': {'limit': limit},
            },
        }


class UserCannotBeAdded(APIException):
    """One of the two has blocked the other. Only the person who did the blocking is told that."""
    status_code = status.HTTP_400_BAD_REQUEST
    default_code = 'user_cannot_be_added'

    def __init__(self, *, blocked_by_requester):
        self.detail = {
            'detail': (
                'You have blocked this user. Unblock them to add them.' if blocked_by_requester
                else 'This user cannot be added.'
            ),
            'error': {
                'code': USER_CANNOT_BE_ADDED_CODE,
            },
        }


class InviteEmailLimitReached(APIException):
    """No more invitation emails today, for this guest or from this connection."""
    status_code = status.HTTP_429_TOO_MANY_REQUESTS
    default_code = 'invite_email_limit_reached'

    def __init__(self, limit):
        self.detail = {
            'detail': 'Too many invitation emails sent today. Please try again tomorrow.',
            'error': {
                'code': 'RATE_LIMIT_EXCEEDED',
                'meta': {'limit': limit, 'window': 'day', 'action': 'invitation emails'},
            },
        }
