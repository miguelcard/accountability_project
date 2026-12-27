import logging
import uuid
from django.db import models, transaction
from django.utils import timezone
from datetime import timedelta
from Models.users.models import User
from django.core.exceptions import ValidationError

logger = logging.getLogger(__name__)

MAX_CREATED_SPACES_PER_USER = 3
# Total members (creator included) a single space can have on the free tier
MAX_MEMBERS_PER_SPACE_FREE_TIER = 7
SPACE_MEMBER_LIMIT_REACHED_CODE = 'SPACE_MEMBER_LIMIT_REACHED'


def get_member_limit(space):
    """
    Single place that decides how many members a space can have.
    Everything that enforces or displays the limit goes through here, so when paid plans exist
    only this function needs to look at the space creator's plan.
    """
    return MAX_MEMBERS_PER_SPACE_FREE_TIER


def member_limit_validation_error(limit):
    """Builds the ValidationError raised when a space already has the maximum members its plan allows."""
    message = (
        f'This space has reached the maximum of {limit} members on the free tier. '
        f'No more people can be added or invited.'
    )
    return ValidationError({'error': ValidationError(message, code=SPACE_MEMBER_LIMIT_REACHED_CODE)})


def is_member_limit_error(error):
    """True if a (possibly re-wrapped by full_clean) ValidationError is the space member limit one."""
    return any(
        getattr(e, 'code', None) == SPACE_MEMBER_LIMIT_REACHED_CODE
        for errors in getattr(error, 'error_dict', {}).values()
        for e in errors
    )


class Space(models.Model):

    creator = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='owned_spaces')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    tags = models.ManyToManyField('habits.HabitTag', blank=True)
    name = models.CharField(max_length=100)
    description = models.TextField(max_length=255, blank=True, null=True)
    members = models.ManyToManyField(User, related_name='user_spaces', through='SpaceRole')
    icon_alias = models.CharField(max_length=50, blank=True, null=True, help_text=("the alias of the icon for this space, according to the frontend alias to icon mapper"))
    
    def __str__(self):
        return f'[{self.id}] {self.name}'

    class Meta:
        verbose_name = 'Space'
        verbose_name_plural = 'Spaces'
        ordering = ['-created_at']
        db_table = 'space'

    @property
    def member_limit(self):
        return get_member_limit(self)

    def valid_pending_invites(self, exclude_email=None):
        """Unaccepted, unexpired invites. They hold a seat until they are accepted or expire."""
        invites = self.pending_invites.filter(accepted=False, expires_at__gt=timezone.now())
        if exclude_email:
            invites = invites.exclude(email__iexact=exclude_email)
        return invites

    def is_full(self, include_pending_invites=False, exclude_invite_email=None):
        """
        True when no more members can be added. With include_pending_invites the seats reserved by
        valid pending invites also count; exclude_invite_email ignores the invite of that email
        (e.g. the one being replaced, or the one belonging to the user about to be added).
        """
        occupied = self.spaceroles.count()
        if include_pending_invites:
            occupied += self.valid_pending_invites(exclude_email=exclude_invite_email).count()
        return occupied >= self.member_limit

    # This save method is called everytime a space is created or edited (saved)
    # Checks that the user creating one space (free tier) has not surpassed the limits of the maximum amout of spaces he can create MAX_CREATED_SPACES_PER_USER
    def save(self, *args, **kwargs):
        # Only enforce the creation limit when creating a new Space (no primary key yet)
        if not self.pk:
            # number of existing spaces where the user is already a creator:
            existing_created_spaces_by_user = Space.objects.filter(creator=self.creator).count()
            if (self.creator is not None):
                logger.info(f'user "{self.creator.username}" creating space with name {self.name}')
            else:
                logger.info(f'space with name {self.name} being created and has no creator')
            logger.info(f'number of existing_created_spaces_by_user: "{existing_created_spaces_by_user}"')

            if existing_created_spaces_by_user >= MAX_CREATED_SPACES_PER_USER:
                if (self.creator is not None):
                    logger.info(f'raising error for user "{self.creator.username}" when creating space with name {self.name} because he exceeds the maximum allowed created spaces')
                raise ValidationError({
                        'creator': f'You’ve reached the limit of creating '
                                  f'{MAX_CREATED_SPACES_PER_USER} spaces on the free tier.\n You can still join spaces created by other users.'
                    })
        else:
            # Editing an existing space — do not enforce created-space limit
            if (self.creator is not None):
                logger.info(f'user "{self.creator.username}" editing space id {self.pk} with name {self.name}')
            else:
                logger.info(f'editing space id {self.pk} with name {self.name} and no creator')

        super(Space, self).save(*args, **kwargs)


class SpaceRole(models.Model):

    MAX_BELONGED_SPACES_PER_USER = 4
    ROLES = [
    ('admin', 'admin'),
    ('member', 'member')
    ]
    role = models.CharField(choices=ROLES, max_length=20, help_text=("Character field with the choices of 'admin' or 'member'"))
    member = models.ForeignKey(User, on_delete=models.CASCADE, related_name='spaceroles', help_text=("PK of the user"))
    space = models.ForeignKey(Space, on_delete=models.CASCADE, related_name='spaceroles', help_text=("PK of the space"))
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    # here interesting fields can be added on how users are invited to groups
    # date_joined = models.DateField()
    # invite_reason ... way = models.CharField(max_length=64)
    
    def __str__(self):
        return '[' + str(self.id) + '] ' + self.role + ' - '+ self.member.username +  ' ['+ str(self.member.id) +']' + ' - '+ self.space.name + ' ['+ str(self.space.id) +']'
    
    # This method is called during the saving of a SpaceRole (called from save() method)
    # We check thatn newly created space roles ans check for both that the user does not exceed the number of spaces where he belongs
    # and that the user does not exceed the number of spaces where he is a creator, a space role is also created when a user creates a space. 
    def clean(self):
        # Only enforce on *new* records (i.e. no self.pk / self.id yet)
        if not self.pk:
            # 0) a user can only have one role in a space; never overwrite an existing role
            if self.space_id and self.member_id and SpaceRole.objects.filter(
                space_id=self.space_id, member_id=self.member_id
            ).exists():
                raise ValidationError({
                    'error': 'This user is already a member of this space.'
                })

            # 1) spaces where the user is the creator:
            created_spaces_count = Space.objects.filter(creator=self.member).count()

            if created_spaces_count > MAX_CREATED_SPACES_PER_USER:
                logger.info(f'User may not be able to create more than "{MAX_CREATED_SPACES_PER_USER}" spaces, validation error is thrown')
                raise ValidationError({
                    'member': f'You’ve reached the limit of creating '
                              f'{MAX_CREATED_SPACES_PER_USER} spaces on the free tier.\n You can still join spaces created by other users.'
                })
            
            # 2) spaces where the user belongs (with any role):
            total_spaces_count = SpaceRole.objects.filter(member=self.member).count()
            if total_spaces_count >= self.MAX_BELONGED_SPACES_PER_USER:
                logger.info(f'The user you are trying to invite may not be able to belong to more than "{self.MAX_BELONGED_SPACES_PER_USER}" spaces, validation error is thrown')
                raise ValidationError({
                        'error': f'{self.member.username} already belongs to the maximum of '
                                f'{self.MAX_BELONGED_SPACES_PER_USER} spaces for the free tier.'
                    })

            # 3) members of the target space (creator included), hard ceiling for every path that adds a member.
            # Pending invites are not counted here: an invite being accepted already holds its own seat.
            if self.space_id and self.space.is_full():
                logger.info(f'Space {self.space_id} already has the maximum of "{self.space.member_limit}" members, validation error is thrown')
                raise member_limit_validation_error(self.space.member_limit)

    # A user can have only one "SpaceRole" in each space. Updating an existing role must update
    # it in place; creating a second role for the same (member, space) pair is rejected instead
    # of overwriting the existing role.
    def save(self, *args, **kwargs):
        # Atomic so a failed validation leaves nothing half-done, and the space row is locked
        # so two simultaneous additions cannot both pass the member limit check.
        with transaction.atomic():
            if self.space_id:
                Space.objects.select_for_update().get(pk=self.space_id)

            # full_clean() will call clean() and validate the unique (member, space) constraint
            self.full_clean()
            super(SpaceRole, self).save(*args, **kwargs)

    class Meta:
        verbose_name = 'Space Role'
        verbose_name_plural = 'Space Roles'
        ordering = ['role']
        db_table = 'space_role'
        constraints = [
            models.UniqueConstraint(fields=['member', 'space'], name='unique_spacerole_member_space'),
        ]


PENDING_INVITE_EXPIRY_DAYS = 7


def _default_invite_expiry():
    return timezone.now() + timedelta(days=PENDING_INVITE_EXPIRY_DAYS)


class PendingInvite(models.Model):
    """
    Tracks an invitation sent to an email address that does not yet have an account.
    When the invited person signs up, they call the accept endpoint with the token to
    join the space.
    """
    email = models.EmailField(help_text="Email address the invitation was sent to.")
    space = models.ForeignKey(Space, on_delete=models.CASCADE, related_name='pending_invites')
    invited_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='sent_invites',
    )
    token = models.UUIDField(default=uuid.uuid4, unique=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField(default=_default_invite_expiry)
    accepted = models.BooleanField(default=False)
    accepted_at = models.DateTimeField(null=True, blank=True)

    def __str__(self):
        return f'[{self.id}] {self.email} → {self.space.name}'

    @property
    def is_valid(self):
        return not self.accepted and timezone.now() < self.expires_at

    class Meta:
        verbose_name = 'Pending Invite'
        verbose_name_plural = 'Pending Invites'
        ordering = ['-created_at']
        db_table = 'pending_invite'