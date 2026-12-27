from rest_framework import status
from rest_framework.exceptions import APIException

from Models.spaces.models import SPACE_MEMBER_LIMIT_REACHED_CODE


SPACE_MEMBER_ALREADY_EXISTS_CODE = 'ALREADY_SPACE_MEMBER'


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
