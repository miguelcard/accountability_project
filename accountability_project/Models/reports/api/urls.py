from django.urls import path

from Models.reports.api.api import ReportCreateApiView

urlpatterns = [
    path('v1/reports/', ReportCreateApiView.as_view(), name='report-create'),
]
