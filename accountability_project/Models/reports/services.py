import logging

from django.conf import settings

from Models.habits.models import BaseHabit
from Models.reports.models import Report
from Models.spaces.models import Space, SpaceRole
from utils.email_service import send_report_notification_email

logger = logging.getLogger(__name__)


def find_target(reporter, target_type, target_id):
    """
    The reported thing, if the reporter can see it: only members of a space see its name, its habits and
    each other. Returns (author, space, text), or None.
    """
    if target_type == Report.Target.SPACE:
        space = Space.objects.filter(pk=target_id, members=reporter).first()
        if space is None:
            return None
        return None, space, f'name: {space.name}\ndescription: {space.description or ""}'

    if target_type == Report.Target.USER:
        role = SpaceRole.objects.filter(member_id=target_id, space__members=reporter).select_related('member', 'space').first()
        if role is None:
            return None
        user = role.member
        return user, role.space, f'username: {user.username}\nname: {user.name or ""}\nabout: {user.about or ""}'

    habit = BaseHabit.objects.filter(pk=target_id, spaces__members=reporter).first()
    if habit is None:
        return None
    space = habit.spaces.filter(members=reporter).first()
    return habit.owner, space, f'title: {habit.title}\ndescription: {habit.description or ""}'


def notify_moderator(report):
    """Best effort: the report is stored whether or not the email goes out. Never raises."""
    logger.warning('New report id=%s type=%s reason=%s', report.pk, report.target_type, report.reason)
    if not settings.REPORT_NOTIFICATION_EMAIL:
        return
    try:
        send_report_notification_email(
            settings.REPORT_NOTIFICATION_EMAIL, report.pk, report.get_target_type_display(), report.get_reason_display()
        )
    except Exception:
        logger.exception('Could not email about report id=%s', report.pk)
