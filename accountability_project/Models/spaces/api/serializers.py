import logging
from django.db import models, transaction
from django.db.models import fields
from rest_framework import serializers
from Models.spaces.models import Space, SpaceRole, PendingInvite
from Models.spaces.api.exceptions import SpaceMemberAlreadyExists, SpaceMemberLimitReached, UserCannotBeAdded
from Models.habits.api.serializers import HabitTagSerializer
from Models.habits.models import BaseHabit, RecurrentHabit
from Models.habits.api.serializers import GoalSerializerToRead, RecurrentHabitSerializerToRead
from Models.users.models import Block, User
import re

logger = logging.getLogger(__name__)

# Tells an email address from a username. Allows '+' and the other characters that are valid before the @.
EMAIL_PATTERN = re.compile(r"^[\w.!#$%&'*+/=?^`{|}~-]+@[a-zA-Z\d.-]+\.[a-zA-Z]{2,}$")

class SimpleUserSerializer(serializers.ModelSerializer):
    """
    Serializer to retrieve general information about the users belonging to the space, which other users can also see.
    Never add the email address or other private data here.
    If space context is provided, includes spacerole information for that specific space.
    """
    spacerole = serializers.SerializerMethodField()
    
    class Meta:
        model = User
        fields = (
            "id",
            "username",
            "name",
            "avatar_seed",
            "about",
            "is_active",
            "spacerole"
        )
        read_only_fields = (
            "id",
            "username",
            "name",
            "avatar_seed",
            "about",
            "is_active",
            "spacerole"
        )
    
    def get_spacerole(self, obj):
        """
        Returns the spacerole information for this user in the context space.
        Returns None if no space context is provided.
        """
        space = self.context.get('space')
        if not space:
            return None
        
        # Use prefetched data if available, otherwise query
        if hasattr(obj, '_spaceroles_cache'):
            spaceroles = [sr for sr in obj._spaceroles_cache if sr.space_id == space.id]
            spacerole = spaceroles[0] if spaceroles else None
        else:
            try:
                spacerole = SpaceRole.objects.get(member=obj, space=space)
            except SpaceRole.DoesNotExist:
                return None
        
        if spacerole:
            return {
                "id": spacerole.id,
                "role": spacerole.role,
                "created_at": spacerole.created_at,
                "updated_at": spacerole.updated_at
            }
        return None
        
        
class SpaceSerializer(serializers.ModelSerializer):
    
    # Habits are linked from their own side (see the habit serializers), by their owner
    space_habits = serializers.PrimaryKeyRelatedField(many=True, read_only=True)

    class Meta:
        model = Space
        fields = '__all__'
        read_only_fields = (
            'creator',
            # members?
        )
    
    def to_representation(self, instance):
        serializer = SpaceSerializerToRead(instance, context=self.context)
        return serializer.data

class SpaceSerializerToRead(serializers.ModelSerializer):
    tags = HabitTagSerializer(many=True, read_only=True)
    members_count = serializers.IntegerField(read_only=True)
    members_limit = serializers.SerializerMethodField()
    habits_count = serializers.IntegerField(read_only=True)
    space_habits = serializers.PrimaryKeyRelatedField(read_only=True, many=True) # possibly create a nested serializer for this one
    creator = SimpleUserSerializer(read_only=True)
    
    class Meta:
        model = Space
        fields = '__all__'

    def get_members_limit(self, obj):
        return obj.member_limit

class SpaceSerializerToReadWithHabitsAndMembers(serializers.ModelSerializer):
    tags = HabitTagSerializer(many=True, read_only=True)
    members_count = serializers.IntegerField(read_only=True)
    members_limit = serializers.SerializerMethodField()
    habits_count = serializers.IntegerField(read_only=True)
    members = SimpleUserSerializer(many=True, read_only=True)
    # shows the detailed habits that belong to this space
    space_habits = serializers.SerializerMethodField(method_name='get_space_habits')

    class Meta:
        model = Space
        fields = '__all__'
        read_only_fields = (
            'creator',
            'space_habits'
        )
    
    def get_space_habits(self, obj):
        habits = obj.space_habits.all().select_subclasses()
        response_data = []
        for habit in habits:
            if habit.type == 'recurrent':
                specific_serializer = RecurrentHabitSerializerToRead(habit, context=self.context)
            else:
                specific_serializer = GoalSerializerToRead(habit, context=self.context)
            response_data.append(specific_serializer.data)

        return response_data

    def get_members_limit(self, obj):
        return obj.member_limit

class SpaceRoleSerializer(serializers.ModelSerializer):
    """
    When the client (frontend) adds a user to a space, it is easier for it to send the users username or email instead of its PK,
    which is what the SpaceRole would accept. This serializer takes care of that.
    """
    username_email = serializers.CharField(write_only=True, help_text=("username or email of the user to be added to the space"))
    
    class Meta:
        model = SpaceRole
        fields = ['username_email', 'role', 'space']
    
    def create(self, validated_data):
        user = self.extract_user_from_username_or_email(validated_data)

        # Locking the space row serializes concurrent additions so the membership check and
        # seat count below cannot go stale.
        with transaction.atomic():
            space = Space.objects.select_for_update().get(pk=validated_data['space'].pk)
            # Adding an existing member must never overwrite their role. Role changes happen only
            # through the admin-only SpaceRoleEditApiView endpoint.
            if space.spaceroles.filter(member=user).exists():
                raise SpaceMemberAlreadyExists()
            self.check_nobody_is_blocked_orelse_throw_error(self.context['request'].user, user)
            self.check_number_of_spaces_where_user_belongs_orelse_thow_validation_error(user)
            self.check_space_has_room_for_user_orelse_throw_validation_error(space, user)
            space_role = SpaceRole.objects.create(member=user, **validated_data)  # Create SpaceRole with user instance
        return space_role

    @staticmethod
    def check_nobody_is_blocked_orelse_throw_error(requester, user):
        if Block.exists_between(requester, user):
            raise UserCannotBeAdded(blocked_by_requester=Block.objects.filter(blocker=requester, blocked=user).exists())

    def check_space_has_room_for_user_orelse_throw_validation_error(self, space, user):
        # Seats held by valid pending invites count too, except the invite sent to this same user's email
        # (they already have an account, adding them directly replaces that invite)
        if space.is_full(include_pending_invites=True, exclude_invite_email=user.email):
            logger.info(f'SpaceRole Serializer error: space {space.pk} has no seats left (limit "{space.member_limit}"), validation error is thrown')
            raise SpaceMemberLimitReached(space.member_limit)
    
    def check_number_of_spaces_where_user_belongs_orelse_thow_validation_error(self, user):
        if user and user.spaceroles.count() >= SpaceRole.MAX_BELONGED_SPACES_PER_USER:
            logger.info(f'SpaceRole Serializer error: User may not be able to belong to more than "{SpaceRole.MAX_BELONGED_SPACES_PER_USER}" spaces, validation error is thrown')
            raise serializers.ValidationError({
                'error': f'{user.username} has reached the limit of belonging to a maximum of '
                          f'{SpaceRole.MAX_BELONGED_SPACES_PER_USER} spaces on the free tier. Therefore the user can not be added to this space.'
            })
    
    def extract_user_from_username_or_email(self, validated_data):
        username_email = validated_data.pop('username_email').strip()  # Remove username from validated data

        # distinguish if the the string sent is the user's username or email
        try:
            if EMAIL_PATTERN.match(username_email):
                user = User.objects.get(email__iexact=username_email)   # Get user instance by email
            else:
                user = User.objects.get(username=username_email.lower())  # Usernames are stored lowercase
        except User.DoesNotExist:
            raise serializers.ValidationError({
                'username_email': f'No user found with username or email "{username_email}".'
            })
        return user


class PendingInviteSerializer(serializers.ModelSerializer):
    """
    A pending invite as shown to the members of its space. The token is deliberately NOT exposed:
    it is the secret that lets someone join the space.
    Context: 'is_space_admin' (bool) tells whether the request user is an admin of the space.
    """
    invited_by_username = serializers.CharField(source='invited_by.username', read_only=True, default=None)
    can_revoke = serializers.SerializerMethodField()

    class Meta:
        model = PendingInvite
        fields = ['id', 'email', 'invited_by_username', 'created_at', 'expires_at', 'can_revoke']
        read_only_fields = fields

    def get_can_revoke(self, obj):
        request = self.context.get('request')
        return bool(
            self.context.get('is_space_admin')
            or (request and obj.invited_by_id is not None and obj.invited_by_id == request.user.id)
        )


class SpaceRoleSerializerForEdition(serializers.ModelSerializer):
    """
    With space field read only and member (user) read only -> the only way of adding a new user to the space should be only by creating a new space role
    """
    class Meta:
        model = SpaceRole
        fields = '__all__'
        read_only_fields = (
            'space',
            'member'
        )