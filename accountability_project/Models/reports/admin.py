from django.contrib import admin

from Models.reports.models import Report


@admin.register(Report)
class ReportAdmin(admin.ModelAdmin):
    list_display = ('id', 'created_at', 'status', 'target_type', 'reason', 'reported_user', 'space', 'reporter')
    list_filter = ('status', 'target_type', 'reason')
    search_fields = ('reported_text', 'details', 'reporter__username', 'reported_user__username')
    # What was reported is evidence: only the status can be changed
    readonly_fields = (
        'created_at', 'reporter', 'target_type', 'target_id', 'reported_user', 'space', 'reason', 'details', 'reported_text',
    )
    actions = ['mark_resolved']

    @admin.action(description='Mark as resolved')
    def mark_resolved(self, request, queryset):
        queryset.update(status=Report.Status.RESOLVED)

    def has_add_permission(self, request):
        return False
