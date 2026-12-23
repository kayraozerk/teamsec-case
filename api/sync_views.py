"""POST /api/sync and GET /api/sync/{job_id} (plan §7.1, §7.2)."""

import uuid

from django.http import Http404
from rest_framework.response import Response
from rest_framework.views import APIView

from adapter.job_queue import request_sync
from adapter.models import DatasetState, SyncJob, SyncStatus, ValidationSummary
from adapter.tenancy import parse_loan_type
from api.auth import tenant_from_request

# Outcomes that leave the warehouse as it was.
KEEPS_OLD_DATA = (SyncStatus.REJECTED, SyncStatus.FAILED, SyncStatus.UNCHANGED)


class SyncView(APIView):
    def post(self, request):
        tenant_id = tenant_from_request(request)  # NEDEN first: a foreign tenant is always 403
        body = request.data if isinstance(request.data, dict) else {}
        loan_type = parse_loan_type(body.get("loan_type"))
        job, existed = request_sync(tenant_id, loan_type)
        # NEDEN 202 and not 200: the job is only queued here; the worker process runs it.
        return Response(
            {
                "job_id": str(job.pk),
                "tenant_id": tenant_id,
                "loan_type": loan_type,
                "status": job.status,
                # true = no new job row: follow the one that is active or being retried
                "deduplicated": existed,
                "status_url": f"/api/sync/{job.pk}",
            },
            status=202,
        )


class SyncJobView(APIView):
    def get(self, request, job_id):
        tenant_id = tenant_from_request(request)
        # NEDEN for_tenant: a job of another bank is "not found" (404), exactly like an id that
        # does not exist, so nobody can find out which job ids are real.
        job = SyncJob.objects.for_tenant(tenant_id).get(pk=_parse_uuid(job_id))
        # NEDEN first(), not get(): a tenant may not have the state row yet; its job exists.
        state = DatasetState.objects.for_tenant(tenant_id).filter(loan_type=job.loan_type).first()
        active_version = state.active_version if state else None
        return Response(
            {
                "job_id": str(job.pk),
                "tenant_id": tenant_id,
                "loan_type": job.loan_type,
                "trigger": job.trigger,
                "status": job.status,
                "stage": job.stage,
                "attempts": job.attempts,
                "source_version": job.source_version,
                "active_version": active_version,
                "previous_data_preserved": active_version is not None
                and job.status in KEEPS_OLD_DATA,
                "error_code": job.error_code,
                "error_message": job.error_message,
                "engine": job.engine,
                "engine_version": job.engine_version,
                "validation": _validation(tenant_id, job),
                "counts": job.counts,
                "timings_ms": job.timings,
                "created_at": job.created_at,
                "started_at": job.started_at,
                "finished_at": job.finished_at,
            }
        )


def _parse_uuid(value: str) -> uuid.UUID:
    try:
        return uuid.UUID(value)
    except ValueError:
        raise Http404 from None


def _validation(tenant_id: str, job: SyncJob) -> dict:
    """`errors` and `warnings` count rules; how many rows a rule hit is in its own `count`."""
    rows = list(
        ValidationSummary.objects.for_tenant(tenant_id)
        .filter(job=job)
        .order_by("severity", "rule_id", "file")  # alphabetical: ERROR, FIX, WARNING
    )
    return {
        "errors": sum(row.severity == "ERROR" for row in rows),
        "warnings": sum(row.severity == "WARNING" for row in rows),
        "rules": [
            {
                "rule_id": row.rule_id,
                "severity": row.severity,
                "file": row.file,
                "count": row.count,
                "samples": row.samples,
            }
            for row in rows
        ],
    }
