"""Read API: data, profiling, job history, validation summary, LLM mappings.

Every view does the same three steps: tenant from the credential (403), parameter whitelist
and values (400), then queries that start with `.for_tenant(tenant)`.
"""

import uuid
from decimal import Decimal

from rest_framework.response import Response
from rest_framework.views import APIView

from adapter.models import (
    DatasetState,
    FactInstallment,
    FactLoan,
    LlmMapping,
    SyncJob,
    ValidationSummary,
)
from adapter.profiling import read_profiles
from adapter.tenancy import InvalidRequest, parse_loan_type
from api.auth import tenant_from_request
from api.filters import ALLOWED_FILTERS, PAGE_PARAMS, check_params, filter_conditions
from api.pagination import paginate
from api.snapshot import read_snapshot

# NEDEN hidden: tenant/loan_type are in the envelope, source_version is `snapshot_version`,
# batch_job_id is internal traceability.
HIDDEN_COLUMNS = {"tenant_id", "loan_type", "batch_job_id", "source_version"}

# resource -> (model, order). NEDEN primary key order: unique, so no row can repeat or be
# skipped between two pages (tenant_id and loan_type are fixed by the filter).
RESOURCES = {
    "loans": (FactLoan, ("loan_account_number",)),
    "installments": (FactInstallment, ("loan_account_number", "installment_number")),
}

JOB_COLUMNS = (
    "loan_type",
    "trigger",
    "status",
    "stage",
    "source_version",
    "error_code",
    "error_message",
    "engine",
    "engine_version",
    "attempts",
    "counts",
    "created_at",
    "started_at",
    "finished_at",
)


def _columns(model) -> list[str]:
    return [f.attname for f in model._meta.concrete_fields if f.attname not in HIDDEN_COLUMNS]


def _as_json(row: dict) -> dict:
    # NEDEN by hand: DRF's JSON encoder turns a bare Decimal into a float and loses cents.
    # `:f` never prints an exponent (a zero rate is "0.0000000000", not "0E-10").
    return {k: f"{v:f}" if isinstance(v, Decimal) else v for k, v in row.items()}


def _job_json(job: SyncJob) -> dict:
    body = {"job_id": str(job.id), **{name: getattr(job, name) for name in JOB_COLUMNS}}
    body["timings_ms"] = job.timings  # same key as GET /api/sync/{job_id}
    return body


def _optional_loan_type(request) -> str | None:
    value = request.query_params.get("loan_type")
    return None if value is None else parse_loan_type(value)


def jobs_of(tenant: str, loan_type: str | None):
    """The tenant's sync jobs, newest first (`id` breaks ties so pages stay stable)."""
    jobs = SyncJob.objects.for_tenant(tenant).order_by("-created_at", "id")
    return jobs.filter(loan_type=loan_type) if loan_type else jobs


class DataView(APIView):
    """GET /api/data: one page of loans or installments of one (tenant, loan_type)."""

    def get(self, request):
        tenant = tenant_from_request(request)
        resource = request.query_params.get("resource", "loans")
        if resource not in RESOURCES:
            raise InvalidRequest(f"resource must be one of {', '.join(RESOURCES)}")
        allowed = ("loan_type", "resource", *PAGE_PARAMS, *ALLOWED_FILTERS[resource])
        check_params(request, allowed)
        loan_type = parse_loan_type(request.query_params.get("loan_type"))
        conditions = filter_conditions(request, resource)

        model, order = RESOURCES[resource]
        rows = model.objects.for_tenant(tenant).filter(loan_type=loan_type, **conditions)
        state = DatasetState.objects.for_tenant(tenant).filter(loan_type=loan_type)
        # NEDEN version, count and rows in one snapshot: they must describe the same publish.
        with read_snapshot():
            version = state.values_list("active_version", flat=True).first()
            paging, page = paginate(request, rows.order_by(*order).values(*_columns(model)))

        head = {"tenant_id": tenant, "loan_type": loan_type, "resource": resource}
        results = [_as_json(row) for row in page]
        return Response({**head, "snapshot_version": version, **paging, "results": results})


class ProfilingView(APIView):
    """GET /api/profiling: the profile computed at publish time (nothing is computed here)."""

    def get(self, request):
        tenant = tenant_from_request(request)
        check_params(request, ("loan_type",))
        loan_type = parse_loan_type(request.query_params.get("loan_type"))
        # NEDEN no read_snapshot: it is a single SELECT, which is consistent by itself.
        return Response(read_profiles(tenant, loan_type))


class JobsView(APIView):
    """GET /api/jobs: sync history, optionally of one loan type."""

    def get(self, request):
        tenant = tenant_from_request(request)
        check_params(request, ("loan_type", *PAGE_PARAMS))
        loan_type = _optional_loan_type(request)
        with read_snapshot():
            paging, jobs = paginate(request, jobs_of(tenant, loan_type))
        head = {"tenant_id": tenant, "loan_type": loan_type}
        return Response({**head, **paging, "results": [_job_json(job) for job in jobs]})


def _parse_job_id(raw: str) -> uuid.UUID:
    try:
        return uuid.UUID(raw)
    except ValueError:
        raise InvalidRequest("job_id must be a UUID") from None


def _find_job(tenant: str, loan_type: str | None, job_id: uuid.UUID | None) -> SyncJob | None:
    jobs = jobs_of(tenant, loan_type)
    if job_id is None:
        return jobs.first()  # the latest job; None when the tenant never synced
    # NEDEN get on the scoped queryset: another tenant's job and a missing one are both 404.
    return jobs.get(id=job_id)


class ValidationView(APIView):
    """GET /api/validation: rule-level summary of one job (default: the latest job)."""

    def get(self, request):
        tenant = tenant_from_request(request)
        check_params(request, ("loan_type", "job_id"))
        loan_type = _optional_loan_type(request)
        raw = request.query_params.get("job_id")
        job_id = None if raw is None else _parse_job_id(raw)

        with read_snapshot():
            job = _find_job(tenant, loan_type, job_id)
            rules = []
            if job:
                rows = ValidationSummary.objects.for_tenant(tenant).filter(job=job)
                columns = ("rule_id", "severity", "file", "count", "samples")
                rules = list(rows.order_by("rule_id", "file", "id").values(*columns))

        return Response(
            {
                "tenant_id": tenant,
                "job_id": str(job.id) if job else None,
                "loan_type": job.loan_type if job else loan_type,
                "status": job.status if job else None,
                "source_version": job.source_version if job else None,
                "rules": rules,
            }
        )


class LlmMappingsView(APIView):
    """GET /api/llm-mappings: which code the LLM gave to which unknown value, and when.

    NEDEN no loan_type: an answer belongs to a column and is used for both loan types.
    """

    def get(self, request):
        tenant = tenant_from_request(request)
        check_params(request, PAGE_PARAMS)
        columns = ("field", "value", "code", "model", "created_at", "job_id")
        rows = LlmMapping.objects.for_tenant(tenant).order_by("-created_at", "-id")
        with read_snapshot():
            paging, page = paginate(request, rows.values(*columns))
        return Response({"tenant_id": tenant, **paging, "results": page})
