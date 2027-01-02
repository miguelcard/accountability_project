from django.db import models

from Models.spaces.models import Space
from Models.users.models import User


class Report(models.Model):
    """
    A user telling us that something breaks the terms. It keeps a copy of the reported text, so it can
    still be judged after the content, or an account, was edited or deleted.
    """

    class Target(models.TextChoices):
        USER = 'user', 'User'
        SPACE = 'space', 'Space'
        HABIT = 'habit', 'Habit'

    class Reason(models.TextChoices):
        HARASSMENT = 'harassment', 'Harassment or bullying'
        HATE = 'hate', 'Hate speech'
        SEXUAL = 'sexual', 'Sexual content'
        VIOLENCE = 'violence', 'Violence, self-harm or illegal'
        SPAM = 'spam', 'Spam or unwanted invitation'
        IMPERSONATION = 'impersonation', 'Impersonation or private information'
        OTHER = 'other', 'Something else'

    class Status(models.TextChoices):
        OPEN = 'open', 'Open'
        RESOLVED = 'resolved', 'Resolved'

    reporter = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='reports_made')
    target_type = models.CharField(max_length=10, choices=Target.choices)
    target_id = models.PositiveBigIntegerField()
    # Who the report is about. Empty for spaces: any member may have written their name or description.
    reported_user = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='reports_received')
    space = models.ForeignKey(Space, on_delete=models.SET_NULL, null=True, blank=True, related_name='reports')
    reason = models.CharField(max_length=20, choices=Reason.choices)
    details = models.CharField(max_length=500, blank=True)
    reported_text = models.TextField()
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.OPEN)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        db_table = 'report'

    def __str__(self):
        return f'Report #{self.pk}: {self.target_type} {self.target_id} ({self.reason})'
