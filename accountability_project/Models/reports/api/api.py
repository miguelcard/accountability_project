from django.db import transaction
from django.utils.decorators import method_decorator
from django_ratelimit.decorators import ratelimit
from rest_framework import generics, status
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.response import Response

from Models.reports.api.serializers import ReportSerializer
from Models.reports.models import Report
from Models.reports.services import find_target, notify_moderator


class ReportCreateApiView(generics.GenericAPIView):
    """
    Reports a user, a space or a habit that the request user can see.

    POST /v1/reports/  {target_type, target_id, reason, details?}
    """
    serializer_class = ReportSerializer

    @method_decorator(ratelimit(key='user', rate='20/h', method='POST', block=False))
    def post(self, request):
        if getattr(request, 'limited', False):
            return Response(
                {
                    'detail': 'Too many reports sent. Please try again later.',
                    'error': {'code': 'RATE_LIMIT_EXCEEDED', 'meta': {'limit': 20, 'window': '1 hour', 'action': 'reports'}},
                },
                status=status.HTTP_429_TOO_MANY_REQUESTS,
            )

        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        target = find_target(request.user, data['target_type'], data['target_id'])
        if target is None:
            raise NotFound('There is nothing like that to report.')
        author, space, reported_text = target
        if author == request.user:
            raise ValidationError({'detail': 'You cannot report yourself.'})

        report = Report.objects.create(
            reporter=request.user, reported_user=author, space=space, reported_text=reported_text, **data
        )
        transaction.on_commit(lambda: notify_moderator(report))
        return Response({'id': report.id}, status=status.HTTP_201_CREATED)
