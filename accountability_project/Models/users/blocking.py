"""
Blocking another user.
"""
from django.db import transaction
from django.db.models import Q

from Models.spaces.models import PendingInvite
from Models.users.models import Block


def block_user(blocker, blocked) -> Block:
    with transaction.atomic():
        block, _ = Block.objects.get_or_create(blocker=blocker, blocked=blocked)
        # An unanswered invitation between the two would still let one join the other
        PendingInvite.objects.filter(accepted=False).filter(
            Q(invited_by=blocker, email__iexact=blocked.email) | Q(invited_by=blocked, email__iexact=blocker.email)
        ).delete()
    return block
