"""Test-only URLconf: tiny views that exercise the auth/tenancy helpers like real endpoints."""

from django.urls import path
from rest_framework.response import Response
from rest_framework.views import APIView

from adapter.models import SyncJob
from adapter.tenancy import parse_loan_type
from api.auth import tenant_from_request


class Echo(APIView):
    def get(self, request):
        return Response({"tenant": tenant_from_request(request)})

    def post(self, request):
        return Response({"tenant": tenant_from_request(request)})


class Job(APIView):
    def get(self, request, job_id):
        tenant = tenant_from_request(request)
        job = SyncJob.objects.for_tenant(tenant).get(id=job_id)  # DoesNotExist -> 404
        return Response({"id": str(job.id)})


class Loan(APIView):
    def get(self, request):
        return Response({"loan_type": parse_loan_type(request.query_params.get("loan_type"))})


urlpatterns = [
    path("echo", Echo.as_view()),
    path("job/<uuid:job_id>", Job.as_view()),
    path("loan", Loan.as_view()),
]
