import logging
from django.conf import settings
from django.db.models import Count, Prefetch
from django.shortcuts import get_object_or_404
from django.db import transaction
from firebase_admin import auth as firebase_auth
from django.utils import timezone
from rest_framework import generics, status
from Models.spaces.models import Space, SpaceRole, PendingInvite, PENDING_INVITE_EXPIRY_DAYS, is_member_limit_error
from Models.users.models import User
from Models.users.profile import create_profile
from Models.spaces.api.exceptions import InviteEmailLimitReached, SpaceMemberAlreadyExists, SpaceMemberLimitReached
from Models.spaces.api.serializers import EMAIL_PATTERN, SimpleUserSerializer, SpaceSerializer, SpaceSerializerToReadWithHabitsAndMembers, SpaceRoleSerializer, SpaceRoleSerializerForEdition, PendingInviteSerializer
from django.db.models import Q
from Models.spaces.api.pagination import SpacesPagination, SpaceHabitsPagination, GenericPagination
from Models.habits.models import CheckMark, RecurrentHabitConfigHistory
from django_filters.rest_framework import DjangoFilterBackend
from rest_framework.filters import OrderingFilter, SearchFilter
from Models.habits.models import BaseHabit
from Models.habits.api.serializers import GoalSerializerToRead, RecurrentHabitSerializerToRead
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated
from Models.spaces.api.permissions import BelongsToSpaceFromSpaceRole, HasEqualOrHigherRoleAsNewUser, IsSpaceAdminWhereSpaceRoleBelongsOrReadOnly
from rest_framework.exceptions import NotFound, PermissionDenied
from django.core.exceptions import ValidationError
from rest_framework.exceptions import ValidationError as DRFValidationError
from django_ratelimit.core import is_ratelimited
from django_ratelimit.decorators import ratelimit
from django.utils.decorators import method_decorator
from resend.exceptions import ResendError
from utils.email_service import send_space_invite_email
from Models.notifications.services import notify_user


logger = logging.getLogger(__name__)

# Invitation emails per day. A new guest account costs nothing, so a limit per account alone would stop
# nobody: emails are also counted per connection (IP address), whoever sends them.
GUEST_INVITE_EMAILS_PER_DAY = 5
INVITE_EMAILS_PER_IP_PER_DAY = 20


def email_is_confirmed(user) -> bool:
    """
    Whether the owner of this account has shown that its email address is theirs, by opening a link sent
    to it. Signing up does not require that, so the account may use somebody else's address.
    Anything unclear counts as no: the invitation sent instead reaches whoever really owns the address.
    """
    if not user.firebase_uid:
        return True  # made by an operator, not by signing up
    try:
        record = firebase_auth.get_user(user.firebase_uid)
    except Exception:
        logger.warning('Could not check the email of user id=%s with Firebase', user.pk, exc_info=True)
        return False
    return bool(record.email_verified) and (record.email or '').lower() == (user.email or '').lower()


def count_invite_email_orelse_throw_error(request):
    """Counts one invitation email that is about to be sent, and refuses it if that is one too many."""
    limits = [('invite-email-ip', 'ip', INVITE_EMAILS_PER_IP_PER_DAY)]
    if request.user.is_anonymous_firebase_user:
        # First, so that a guest who is over their own limit does not use up the connection's
        limits.insert(0, ('invite-email-guest', 'user', GUEST_INVITE_EMAILS_PER_DAY))
    for group, key, limit in limits:
        if is_ratelimited(request, group=group, key=key, rate=f'{limit}/d', increment=True):
            logger.warning('Daily invite email limit reached. group=%s user=%s', group, request.user.pk)
            raise InviteEmailLimitReached(limit)


class SpaceRoleCleanupMixin:
    """
    Mixin providing shared cleanup logic for SpaceRole deletion.
    Handles unlinking habits, creator transfer, admin promotion, and empty space deletion.
    """

    def cleanup_space_role(self, space_role, delete_habits=True):
        """
        Performs cleanup after a SpaceRole is deleted:
        - Unlinks/deletes user's habits from the space
        - Promotes a random member to admin if last admin leaves
        - Transfers creator if deleted user was creator
        - Deletes space if no members remain
        Returns True if space was deleted, False otherwise.
        """
        space = space_role.space
        user = space_role.member
        was_admin = space_role.role == 'admin'

        space_role.delete()
        logger.info(f'space role deleted for user with id: {user.id} username: {user.username} and space with id: {space.id} name: {space.name}')
        
        self._unlink_habits(space, user, delete_habits)

        # Delete space if no members remain
        if not space.members.exists():
            logger.info(f'Deleting space which has no more members, space id: "{space.id}" space name: "{space.name}"')
            space.delete()
            return True

        # Promote a random member to admin if no admins remain
        if was_admin and not space.spaceroles.filter(role='admin').exists():
            new_admin_role = space.spaceroles.first()
            if new_admin_role:
                # Use update() to avoid SpaceRole.save() deleting existing record
                SpaceRole.objects.filter(pk=new_admin_role.pk).update(role='admin')
                logger.info(f'Promoted user {new_admin_role.member.username} to admin in space {space.id} after last admin left')

        # Transfer creator role if the removed user was the creator
        if space.creator == user:
            logger.info(f'Removing the creator role from user with id: {user.id} username: {user.username} in the space with id: {space.id} name: {space.name}')
            space.creator = None
            space.save()

        return False

    def _unlink_habits(self, space, user, delete_habits):
        """Unlinks or deletes user's habits from the space."""
        user_habits = user.habits.all()
        space_habits = space.space_habits.all()
        intersection_habits = list(set(user_habits).intersection(space_habits))

        for habit in intersection_habits:
            if delete_habits:
                habit.delete()
            else:
                habit.spaces.remove(space)
                habit.save()


""" ---------views for Spaces--------"""

# GET & POST
class SpacesApiView(generics.ListCreateAPIView):
    """
    Lists Spaces where current user belongs and Creates Spaces with current user as creator.
    POST is rate-limited to 5 requests per IP per hour to prevent anonymous spam.
    """
    serializer_class = SpaceSerializer
    pagination_class = SpacesPagination
    filter_backends = [DjangoFilterBackend, OrderingFilter, SearchFilter]
    filter_fields = ['creator__username', 'creator__name', 'name', 'description', 'members__username', 'tags__name', 'spaceroles__member__username', 'spaceroles__role']  # members_username is the same as spacerole__member__username
    ordering_fields = ['id', 'creator__username', 'creator__name', 'name', 'created_at', 'updated_at', 'tags__name', 'members_count', 'habits_count'] 
    search_fields = ['name', 'tags__name', 'creator__username', 'tags__name', 'description', 'members__username', 'members__name']

    def get_queryset(self):
        return Space.objects.annotate(members_count=Count('members', distinct=True)).annotate(habits_count=Count('space_habits', distinct=True)).filter(Q(members=self.request.user)).prefetch_related('members')

    @method_decorator(ratelimit(key='ip', rate='5/h', method='POST', block=False))
    def post(self, request, *args, **kwargs):
        """Override post to apply IP-based rate limiting on space creation."""
        # django-ratelimit sets request.limited = True when rate is exceeded
        if getattr(request, 'limited', False):
            logger.warning(
                'Rate limit exceeded for space creation. ip=%s user=%s',
                self._get_client_ip(request),
                request.user,
            )
            return Response(
                {
                    'detail': 'Too many space creation requests. Please try again later.',
                    'error': {
                        'code': 'RATE_LIMIT_EXCEEDED',
                        'meta': {'limit': 5, 'window': '1 hour'},
                    },
                },
                status=status.HTTP_429_TOO_MANY_REQUESTS,
            )
        return super().post(request, *args, **kwargs)

    @transaction.atomic
    def perform_create(self, serializer):
        # adds logged in user as creator of the space
        # Wrapped in transaction to ensure Space and SpaceRole are created together
        try:
            space = serializer.save(creator=self.request.user)
            logger.info(f'saving new created space {space.id}')
            # creates a role connection of the user and space as admin
            SpaceRole.objects.create(role='admin', member=self.request.user, space=space)
        except ValidationError as error:
            logger.info(f'space could not be created because it exceeds the max amount of spaces a user can create, user id: {self.request.user}')
            raise DRFValidationError({"errors": error.message_dict})

    @staticmethod
    def _get_client_ip(request) -> str:
        """Extract client IP, respecting X-Forwarded-For from reverse proxies."""
        x_forwarded_for = request.META.get('HTTP_X_FORWARDED_FOR')
        if x_forwarded_for:
            return x_forwarded_for.split(',')[0].strip()
        return request.META.get('REMOTE_ADDR', 'unknown')

        
# GET (detailed) 
class SpacesDetailRetrieveWithHabitsApiView(generics.RetrieveAPIView):
    """
    Retrieves an specific Space if the user is the creator or a member of it, the Space habits are shown in detail in a nested seializer
    """
    serializer_class = SpaceSerializerToReadWithHabitsAndMembers # This could be another serializer class with more details in the "to_representation method" if you choose it as the endpoint for PUT

    def get_queryset(self, *args, **kwargs): 
        return Space.objects.annotate(members_count=Count('members', distinct=True)).annotate(habits_count=Count('space_habits', distinct=True)).filter(Q(creator=self.request.user) | Q(members=self.request.user)).prefetch_related('members')

# GET (detailed), PUT, PATCH
class SpacesDetailApiView(generics.RetrieveUpdateAPIView, SpacesDetailRetrieveWithHabitsApiView): 
    """
    Retrieves an specific Space if the user is the creator or a member of it, serializer shows a simple representation of the space
    """
    # permission_classes = [IsAuthenticated, IsSpaceAdminOrReadOnly] # We will let all members edit things like the title and description of the space
    serializer_class = SpaceSerializer 

# GET
class SpaceHabitsApiView(generics.GenericAPIView):
    """
    Lists all habits from a Space, both recurrent ones and goals
    """
    pagination_class = SpaceHabitsPagination
    filter_backends = [DjangoFilterBackend, OrderingFilter, SearchFilter]
    filter_fields = ['type', 'title', 'recurrenthabit__times', 'recurrenthabit__time_frame', 'goal__start_date', 'goal__finish_date', 'tags__name', 'owner__id', 'owner__username'] 
    ordering_fields = ['id', 'title', 'created_at', 'updated_at', 'type', 'recurrenthabit__times', 'recurrenthabit__time_frame', 'goal__start_date', 'goal__finish_date', 'tags__name', 'owner__id', 'owner__username']
    search_fields = ['title', 'description', 'type', 'recurrenthabit__times', 'recurrenthabit__time_frame', 'tags__name', 'owner__username'] 

    def get(self, request, *args, **kwargs):
        context = {"request": request,}
        space_id = self.kwargs.get("space_pk")
        space = get_object_or_404(Space, id=space_id, members=self.request.user)
        all_habits = BaseHabit.objects.filter(spaces=space).select_subclasses()
        filtered_habits = self.filter_queryset(all_habits)
        page = self.paginate_queryset(filtered_habits)

        query_results = page if page is not None else filtered_habits
        response_data = []
        for habit in query_results:
            if habit.type == 'recurrent':
                specific_serializer = RecurrentHabitSerializerToRead(habit, context=context)
            else:
                specific_serializer = GoalSerializerToRead(habit, context=context)
            response_data.append(specific_serializer.data)

        if page is not None:
            return self.get_paginated_response(response_data)
        return Response(response_data)
            
   
# DELETE (self-removal)
class SpaceRoleDeleteApiView(SpaceRoleCleanupMixin, generics.GenericAPIView):
    """
    Allows a user to remove themselves from a space.
    Also handles creator transfer and space cleanup.
    Note: pk is the Space id, not the SpaceRole id.
    """
    @transaction.atomic
    def delete(self, request, pk=None):
        user = self.request.user
        space = get_object_or_404(Space, pk=pk)
        try:
            space_role = SpaceRole.objects.get(space__id=space.id, member=user.id)
        except SpaceRole.DoesNotExist:
            raise NotFound('User does not belong to the Space')
        
        # TODO for now is not needed to pass the "admin" role to another user if the unlinked user was the ONLY admin 
        self.cleanup_space_role(space_role, delete_habits=True)
        return Response(status=status.HTTP_204_NO_CONTENT)

# POST
class SpaceRoleInviteApiView(generics.CreateAPIView):
    """
    Creates a SpaceRole / a role for a user in a space.
    If the given email does not belong to any existing user, or to one who never confirmed it, a
    PendingInvite is created and an invitation email is sent via Resend so the recipient can join.
    """
    permission_classes = [IsAuthenticated, BelongsToSpaceFromSpaceRole, HasEqualOrHigherRoleAsNewUser]
    serializer_class = SpaceRoleSerializer

    # NOTE on permission ordering: BelongsToSpaceFromSpaceRole.has_permission() calls
    # view.get_serializer(data=request.data).is_valid(raise_exception=True) *before* create()
    # runs below. This only works safely because SpaceRoleSerializer.create() (where the
    # "no user found" error is raised) is never invoked during is_valid(). If user-resolution
    # logic is ever moved into the serializer's validate(), the new-email invite branch below
    # would break silently — keep that logic in create()/perform_create() only.
    @method_decorator(ratelimit(key='user', rate='10/h', method='POST', block=False))
    def create(self, request, *args, **kwargs):
        # django-ratelimit sets request.limited = True when the rate is exceeded. Answer with the same
        # structured 429 as space creation so the frontend can show a readable message instead of a bare 403.
        if getattr(request, 'limited', False):
            logger.warning('Rate limit exceeded for space invites. user=%s', request.user)
            return Response(
                {
                    'detail': 'Too many invitations sent. Please try again later.',
                    'error': {
                        'code': 'RATE_LIMIT_EXCEEDED',
                        'meta': {'limit': 10, 'window': '1 hour', 'action': 'invitations'},
                    },
                },
                status=status.HTTP_429_TOO_MANY_REQUESTS,
            )

        username_email = request.data.get('username_email', '').strip()
        is_email = bool(EMAIL_PATTERN.match(username_email))
        existing = User.objects.filter(email__iexact=username_email).first() if is_email else None

        # An address nobody has gets an invitation by email. So does one whose account never confirmed it:
        # that account may not be its owner's, and only the owner can read the invitation.
        if is_email and (existing is None or not email_is_confirmed(existing)):
            username_email = username_email.lower()
            space_id = request.data.get('space')
            space = get_object_or_404(Space, pk=space_id)
            if existing is not None:
                if space.spaceroles.filter(member=existing).exists():
                    raise SpaceMemberAlreadyExists()
                SpaceRoleSerializer.check_nobody_is_blocked_orelse_throw_error(request.user, existing)

            # Replace any previous pending (unaccepted) invite for this email+space
            # so re-inviting refreshes the expiry and resends the email.
            # Wrapped in a transaction so the delete+create pair is atomic; the email send
            # itself happens outside the transaction (external I/O should not hold a DB lock),
            # and is rolled back manually via invite.delete() below if it fails.
            with transaction.atomic():
                # Lock the space row so two simultaneous invites cannot both take the last seat
                Space.objects.select_for_update().get(pk=space.pk)
                PendingInvite.objects.filter(email__iexact=username_email, space=space, accepted=False).delete()
                # The replaced invite is already deleted above, so a re-invite never counts against itself.
                # If this raises, the atomic block rolls back and the old invite is kept.
                if space.is_full(include_pending_invites=True):
                    logger.info(f'Invite to {username_email} rejected, space {space.id} has no seats left (limit "{space.member_limit}")')
                    raise SpaceMemberLimitReached(space.member_limit)
                # Last check before an email goes out. Raising also keeps the invite that was being replaced
                count_invite_email_orelse_throw_error(request)
                invite = PendingInvite.objects.create(
                    email=username_email,
                    space=space,
                    invited_by=request.user,
                )

            invite_link = f"{settings.FRONTEND_URL}/signup?invite={invite.token}"
            try:
                send_space_invite_email(
                    to_email=username_email,
                    invite_link=invite_link,
                    space_name=space.name,
                    invited_by_username=request.user.username,
                    expiry_days=PENDING_INVITE_EXPIRY_DAYS,
                )
            except ResendError:
                # The email provider refused the request (e.g. unverified sending domain or
                # sandbox restrictions). Not the inviter's fault, so report it as unavailable.
                logger.exception("Resend rejected invite email to %s for space %s", username_email, space.id)
                invite.delete()
                return Response(
                    {"detail": "We can't send invitation emails right now. Please try again later or ask the person to sign up and share their username with you."},
                    status=status.HTTP_503_SERVICE_UNAVAILABLE,
                )
            except Exception:
                logger.exception("Failed to send invite email to %s for space %s", username_email, space.id)
                invite.delete()
                return Response(
                    {"detail": "Failed to send invitation email. Please try again."},
                    status=status.HTTP_500_INTERNAL_SERVER_ERROR,
                )

            logger.info(
                "Pending invite created for email=%s space=%s by user=%s",
                username_email, space.id, request.user.username,
            )
            return Response(
                {"detail": f"Invitation email sent to {username_email}", "invited": True},
                status=status.HTTP_200_OK,
            )

        # Existing user path — delegate to the serializer as before.
        return super().create(request, *args, **kwargs)

    # throw custom error message to the GUI (but error is thrown first from the serializer in case it happens, this is built for extra security)
    def perform_create(self, serializer):
        try:
            spaceRole = serializer.save()
            logger.info(f'saving new space role for invited user {spaceRole.member.username} on space {spaceRole.space.id}')
            self._notify_added_to_space(spaceRole)
        except ValidationError as error:
            if is_member_limit_error(error):
                raise SpaceMemberLimitReached(serializer.validated_data['space'].member_limit)
            logger.info(f'spaceRole could not be created because it invited user exceeds the max amount of spaces he can belong to')
            raise DRFValidationError({"errors": error.message_dict})

    def _notify_added_to_space(self, space_role):
        actor = self.request.user
        recipient = space_role.member
        if recipient.pk == actor.pk:
            return
        # on_commit: no push is sent if the surrounding transaction rolls back
        transaction.on_commit(lambda: notify_user(
            recipient,
            title="Added to a space",
            body=f"{actor.username} added you to {space_role.space.name}",
            data={"type": "space_added", "space_id": space_role.space_id},
        ))

# PUT, PATCH
class SpaceRoleEditApiView(generics.RetrieveUpdateAPIView):
    """
    Admin roles of a Space can:
    - GET: Retrieve a SpaceRole
    - PUT/PATCH: Edit a member's role
    """
    permission_classes = [IsAuthenticated, IsSpaceAdminWhereSpaceRoleBelongsOrReadOnly]
    serializer_class = SpaceRoleSerializer

    def get_queryset(self):
        # below sample code returns all the SpaceRoles that belong to a Space where the request user is an admin, 
        # but it can be replaced by IsSpaceAdminWhereSpaceRoleBelongsOrReadOnly, the only difference is that permission class writes custom error message
        # return SpaceRole.objects.filter(space__in = Space.objects.filter(spaceroles__member=self.request.user, spaceroles__role='admin'))
        return SpaceRole.objects.filter(space__members=self.request.user)

    def get_serializer_class(self):
        serializer_class = self.serializer_class
        if self.request is not None and (self.request.method == 'PUT' or self.request.method == 'PATCH'):
            serializer_class = SpaceRoleSerializerForEdition
        return serializer_class


# DELETE (admin removes another member)
class SpaceMemberRemoveApiView(SpaceRoleCleanupMixin, generics.GenericAPIView):
    """
    Allows space admins to remove other members from the space.
    DELETE /v1/spaces/{space_pk}/members/{user_pk}
    
    Habits are unlinked from the space but preserved as personal habits.
    Handles admin promotion if last admin is removed, creator transfer, and empty space deletion.
    Admins cannot remove themselves - they must use the self-removal endpoint.
    """
    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def delete(self, request, space_pk=None, user_pk=None):
        space = get_object_or_404(Space, pk=space_pk)
        
        # Check if request user is admin of this space
        if not space.spaceroles.filter(member=request.user, role='admin').exists():
            raise DRFValidationError({
                "error": "You must be the admin of the Space to remove members."
            })
        
        # Prevent admin from removing themselves
        if user_pk == request.user.id:
            raise DRFValidationError({
                "error": "You cannot remove yourself from a space using this endpoint. "
                         "Use the self-removal endpoint instead."
            })
        
        # Find the SpaceRole for the target user
        try:
            space_role = SpaceRole.objects.get(space=space, member__id=user_pk)
        except SpaceRole.DoesNotExist:
            raise NotFound('User does not belong to this Space')
        
        # Somebody thrown out must not get back in through an invitation they sent
        PendingInvite.objects.filter(space=space, invited_by=space_role.member, accepted=False).delete()
        self.cleanup_space_role(space_role, delete_habits=False)
        return Response(status=status.HTTP_204_NO_CONTENT)

# GET
class SpaceRolesListApiView(generics.ListAPIView):
    """
    Gets list of all the spaceroles from a space where user belongs
    """
    serializer_class = SpaceRoleSerializer
    pagination_class = GenericPagination
    filter_backends = [DjangoFilterBackend, OrderingFilter, SearchFilter]
    filter_fields = ['role', 'member__id', 'member__username'] 
    ordering_fields = ['id', 'role', 'member__username', 'member__id', 'member__name']
    search_fields = ['id', 'role', 'member__username', 'member__id', 'member__name'] 

    def get_queryset(self):
        space_id = self.kwargs.get("space_pk")
        logger.info(f' Get all roles from space with id: {space_id}')
        space = get_object_or_404(Space, id=space_id, members=self.request.user)
        logger.info(f' Retrieving all roles for space with id: {space_id} and name: {space.name}')
        return space.spaceroles.all()

# GET
class SpaceUsersApiView(generics.ListAPIView):
    """
    Gets list of all the users from the Space with their spacerole information.
    """
    serializer_class = SimpleUserSerializer
    pagination_class = GenericPagination
    filter_backends = [DjangoFilterBackend, OrderingFilter, SearchFilter]
    # filter_fields = [] 
    ordering_fields = [
        "username",
        "is_active",
        "updated_at",
        ]
    # search_fields = [] 

    def get_queryset(self):
        space_id = self.kwargs.get("space_pk")
        logger.info(f' Get all users from space with id: {space_id}')
        space = get_object_or_404(Space, id=space_id, members=self.request.user)
        logger.info(f' Retrieving all users for space with id: {space_id} and name: {space.name}')
        # Prefetch spaceroles to optimize queries
        return space.members.prefetch_related('spaceroles').all()
    
    def get_serializer_context(self):
        """Add space to serializer context so spacerole can be included."""
        context = super().get_serializer_context()
        space_id = self.kwargs.get("space_pk")
        context['space'] = get_object_or_404(Space, id=space_id, members=self.request.user)
        return context

# GET
class CalendarAPIView(generics.ListAPIView):
    """
    Retrieves a list of all habits with their checkmarks for all users in a specific space.
    If the requesting user does not belong to the space a 404 status is returned.
    """
    serializer_class = RecurrentHabitSerializerToRead
    pagination_class = SpaceHabitsPagination

    def get_queryset(self):
        space_id = self.kwargs.get('pk')
        logger.info(f'Get all recurrent habits from space with id: {space_id}')
        space = get_object_or_404(Space, id=space_id, members=self.request.user)
        return space.space_habits.select_subclasses()


# GET — pending invites that are currently holding a seat in the space
class SpacePendingInvitesListApiView(generics.ListAPIView):
    """
    Lists the unaccepted, unexpired invites of a space the user belongs to. They are the invites that
    count towards the space member limit. The invite token is never returned.

    GET /v1/spaces/{space_pk}/invites/
    """
    serializer_class = PendingInviteSerializer
    pagination_class = GenericPagination

    def get_space(self):
        if not hasattr(self, '_space'):
            self._space = get_object_or_404(Space, id=self.kwargs.get("space_pk"), members=self.request.user)
        return self._space

    def get_queryset(self):
        return self.get_space().valid_pending_invites().select_related('invited_by')

    def get_serializer_context(self):
        context = super().get_serializer_context()
        context['is_space_admin'] = self.get_space().spaceroles.filter(member=self.request.user, role='admin').exists()
        return context


# DELETE — revoke a pending invite so its seat is freed and its link stops working
class SpacePendingInviteRevokeApiView(generics.GenericAPIView):
    """
    Revokes a pending (unaccepted) invite. Allowed to the admins of the space and to the person who sent
    the invite. Accepted invites are history and cannot be revoked.

    DELETE /v1/spaces/{space_pk}/invites/{invite_pk}
    """
    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def delete(self, request, space_pk=None, invite_pk=None):
        space = get_object_or_404(Space, pk=space_pk, members=request.user)
        # Locked like in InviteAcceptApiView so a revoke and an accept of the same invite cannot both succeed
        invite = get_object_or_404(
            PendingInvite.objects.select_for_update(), pk=invite_pk, space=space, accepted=False
        )

        is_admin = space.spaceroles.filter(member=request.user, role='admin').exists()
        if not (is_admin or invite.invited_by_id == request.user.id):
            raise PermissionDenied('Only a space admin or the person who sent the invite can revoke it.')

        invite.delete()
        logger.info(
            "User %s revoked pending invite id=%s email=%s from space %s",
            request.user.username, invite_pk, invite.email, space.id,
        )
        return Response(status=status.HTTP_204_NO_CONTENT)


# GET — validate a pending invite token and return masked email + space name
class InviteDetailsApiView(generics.GenericAPIView):
    """
    Returns the masked email and space name for a pending invite token.
    Used by the signup page to show the invited user what space they are joining.

    GET /v1/invites/details/?token=<uuid>
    """
    permission_classes = [IsAuthenticated]
    allow_provisional_user = True  # the invited person is still a guest (no Django user yet) at this point

    @method_decorator(ratelimit(key='ip', rate='60/h', method='GET', block=True))
    def get(self, request, *args, **kwargs):
        token = request.query_params.get('token', '').strip()
        if not token:
            return Response({"detail": "Token is required."}, status=status.HTTP_400_BAD_REQUEST)

        try:
            invite = PendingInvite.objects.select_related('space').get(token=token)
        except (PendingInvite.DoesNotExist, ValidationError):  # ValidationError: not even a UUID
            # Expired invites are eventually purged by the cleanup_expired_invites command.
            return Response(
                {"detail": "This invite link is invalid or has expired."},
                status=status.HTTP_404_NOT_FOUND,
            )

        if invite.accepted:
            return Response({"detail": "This invite has already been used."}, status=status.HTTP_400_BAD_REQUEST)

        if not invite.is_valid:
            return Response({"detail": "This invite has expired."}, status=status.HTTP_400_BAD_REQUEST)

        # Mask the email so it cannot be harvested: jo***@example.com
        # Defensive fallback in case invite.email is ever malformed (e.g. edited via admin/migration).
        if '@' in invite.email:
            local, domain = invite.email.split('@', 1)
            masked_local = local[:2] + '***' if len(local) > 2 else '***'
            masked_email = f"{masked_local}@{domain}"
        else:
            masked_email = '***'

        response = {
            "space_name": invite.space.name,
            "masked_email": masked_email,
        }
        # Optional pre-check so the signup page can reject a mistyped email BEFORE it links the
        # email to the user's Firebase account (which cannot be undone from the page).
        candidate_email = request.query_params.get('email', '').strip()
        if candidate_email:
            response["email_matches"] = candidate_email.lower() == invite.email.lower()
        return Response(response)


def _mark_firebase_email_verified(firebase_uid):
    """Best-effort: a failure here must never undo or fail an accepted invite."""
    try:
        firebase_auth.update_user(firebase_uid, email_verified=True)
    except Exception:
        logger.warning('Could not mark Firebase email as verified for uid=%s', firebase_uid, exc_info=True)


def _user_or_firebase_uid_key(group, request):
    """
    Rate limit key per person. The built-in 'user' key is the user's pk, which is None for a guest
    who has no Django user yet, so every such guest would share one bucket.
    """
    return str(request.user.pk or request.user.firebase_uid)


# POST — accept a pending invite after the user has created an account
class InviteAcceptApiView(generics.GenericAPIView):
    """
    Accepts a pending invite and creates a SpaceRole for the authenticated user.
    The user must have already signed up (i.e. must not be anonymous).

    A person who signed up through the invite link has no Django user yet: it is created here, with the
    `username` they chose, together with the membership (nothing is saved if either fails).

    POST /v1/invites/accept/
    Body: { "token": "<uuid>", "username": "<chosen username, required when the user has no profile yet>" }
    """
    permission_classes = [IsAuthenticated]
    allow_provisional_user = True

    @method_decorator(ratelimit(key=_user_or_firebase_uid_key, rate='20/h', method='POST', block=True))
    @transaction.atomic
    def post(self, request, *args, **kwargs):
        token = request.data.get('token', '').strip()
        if not token:
            return Response({"detail": "Token is required."}, status=status.HTTP_400_BAD_REQUEST)

        # Reject anonymous users — they must complete signup first.
        if request.user.is_anonymous_firebase_user:
            return Response(
                {"detail": "Please complete account registration before accepting an invite."},
                status=status.HTTP_403_FORBIDDEN,
            )

        # Lock the row to prevent two simultaneous requests from both accepting the same invite.
        try:
            invite = PendingInvite.objects.select_for_update().get(token=token)
        except (PendingInvite.DoesNotExist, ValidationError):
            return Response({"detail": "Invite not found."}, status=status.HTTP_404_NOT_FOUND)

        if invite.accepted:
            return Response({"detail": "This invite has already been used."}, status=status.HTTP_400_BAD_REQUEST)

        if not invite.is_valid:
            return Response({"detail": "This invite has expired."}, status=status.HTTP_400_BAD_REQUEST)

        # Case-insensitive comparison to handle email normalisation differences.
        if (request.user.email or '').lower() != invite.email.lower():
            return Response(
                {"detail": "This invite is for a different email address."},
                status=status.HTTP_403_FORBIDDEN,
            )

        user = request.user
        if user.profile_pending:
            # First time this person is persisted: create their user with the username they chose.
            # Raises 400 (username missing/invalid/taken, terms not accepted) and rolls everything back.
            user = create_profile(request.auth, request.data.get('username'), request.data.get('terms_version'))

        try:
            SpaceRole.objects.create(member=user, space=invite.space, role='member')
        except ValidationError as error:
            if is_member_limit_error(error):
                raise SpaceMemberLimitReached(invite.space.member_limit)
            raise DRFValidationError({"errors": error.message_dict})

        invite.accepted = True
        invite.accepted_at = timezone.now()
        invite.save(update_fields=['accepted', 'accepted_at'])

        # The invite was mailed to this address and the email matched above, so ownership of it is
        # proven: mark it verified in Firebase so the user is not asked to verify it again.
        if user.firebase_uid:
            transaction.on_commit(lambda uid=user.firebase_uid: _mark_firebase_email_verified(uid))

        logger.info(
            "User %s accepted invite to space %s (invite id=%s)",
            user.username, invite.space.id, invite.id,
        )
        return Response(
            {"detail": f"Successfully joined space '{invite.space.name}'.", "space_id": invite.space.id},
            status=status.HTTP_201_CREATED,
        )
