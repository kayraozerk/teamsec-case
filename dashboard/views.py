"""The dashboard pages. Each one asks the read API for its data and fills one template."""

import logging
from contextlib import closing
from decimal import Decimal

from django.conf import settings
from django.contrib import messages
from django.shortcuts import redirect, render
from django.views.decorators.http import require_GET, require_POST

from adapter.bank_client import BankClient, BankError, UploadRefused
from adapter.job_queue import ACTIVE, request_sync
from adapter.models import DatasetState, SyncStatus
from adapter.tenancy import LOAN_TYPES
from api.read_views import (
    DataView,
    JobsView,
    LlmMappingsView,
    ProfilingView,
    ValidationView,
    jobs_of,
)
from dashboard.access import read_api, tenant_page
from dashboard.forms import MIB, UploadForm
from dashboard.labels import UPLOAD_ERRORS

logger = logging.getLogger(__name__)

TABS = {
    "loans": "Krediler",
    "installments": "Taksitler",
    "profile": "Profil",
    "validation": "Doğrulama",
    "history": "Geçmiş",
    "mappings": "AI eşlemeleri",
    "upload": "Yükleme",
}
SEVERITIES = ("ERROR", "WARNING", "FIX")  # the order on the validation page
CHECKED = (SyncStatus.SUCCEEDED, SyncStatus.REJECTED)  # jobs that have a validation report


def _current_state(request, tenant: str, loan_type: str) -> dict:
    """The top part of every page: the live version and the newest sync job."""
    jobs = read_api(request, JobsView, loan_type=loan_type, page_size=1)["results"]
    job = jobs[0] if jobs else None
    return {
        "tenant": tenant,
        "loan_type": loan_type,
        "state": DatasetState.objects.for_tenant(tenant).filter(loan_type=loan_type).first(),
        "job": job,
        "job_is_active": job is not None and job["status"] in ACTIVE,
    }


def _page(request, tenant: str, loan_type: str, tab: str, **content):
    frame = {"tab": tab, "tabs": TABS, "loan_types": LOAN_TYPES}
    context = _current_state(request, tenant, loan_type) | frame | content
    return render(request, f"dashboard/{tab}.html", context)


def _given(request, *names: str) -> dict:
    """The listed query parameters that are present and not empty."""
    return {name: request.GET[name] for name in names if request.GET.get(name)}


def home(request):
    return redirect("dashboard:loans", loan_type=LOAN_TYPES[0])


@require_GET
@tenant_page
def loans(request, tenant, loan_type):
    listing = read_api(request, DataView, loan_type=loan_type, **_given(request, "page", "search"))
    profile = read_api(request, ProfilingView, loan_type=loan_type)
    return _page(
        request, tenant, loan_type, "loans", listing=listing, totals=_totals(profile["datasets"])
    )


def _totals(datasets: dict) -> dict | None:
    """The key figures above the loan table.

    NEDEN from the stored profile: counting millions of installments for every page view would be
    slow, and the profile was computed together with exactly this version of the data.
    """
    if not datasets:
        return None
    installments = datasets["payment"]["row_count"]
    status = datasets["payment"]["fields"]["installment_status"]
    # An installment is either PAID or OPEN, so the most frequent count also gives the other one.
    most = status["most_frequent_count"] or 0
    paid = most if status["most_frequent"] == "PAID" else installments - most
    # NEDEN 1 to 99 while both kinds exist: 599 of 600 would round to "%100 paid, 1 not paid".
    paid_pct = round(100 * paid / installments) if installments else 0
    if 0 < paid < installments:
        paid_pct = min(max(paid_pct, 1), 99)
    return {
        "loans": datasets["credit"]["row_count"],
        "average_amount": datasets["credit"]["fields"]["original_loan_amount"]["avg"],
        "installments": installments,
        "paid": paid,
        "open": installments - paid,
        "paid_pct": paid_pct,
    }


@require_GET
@tenant_page
def installments(request, tenant, loan_type):
    listing = read_api(
        request,
        DataView,
        loan_type=loan_type,
        resource="installments",
        **_given(request, "page", "loan_account_number"),
    )
    return _page(request, tenant, loan_type, "installments", listing=listing)


@require_GET
@tenant_page
def profile(request, tenant, loan_type):
    answer = read_api(request, ProfilingView, loan_type=loan_type)
    # NEDEN a loop over whatever the API returns: a new column in the contract shows up here
    # without a change.
    datasets = [
        {
            "name": name,
            "row_count": data["row_count"],
            "fields": data["fields"],
            "with_nulls": _fields_with_nulls(data["fields"]),
        }
        for name, data in answer["datasets"].items()
    ]
    return _page(request, tenant, loan_type, "profile", datasets=datasets)


def _fields_with_nulls(fields: dict) -> list[tuple[str, str]]:
    """(field, null %) for the bar chart, highest first; complete fields would be empty bars."""
    found = [(name, field["null_pct"]) for name, field in fields.items()]
    found = [(name, pct) for name, pct in found if Decimal(pct) > 0]
    return sorted(found, key=lambda pair: Decimal(pair[1]), reverse=True)


@require_GET
@tenant_page
def validation(request, tenant, loan_type):
    job_id = request.GET.get("job_id") or _last_checked_job(tenant, loan_type)
    report, groups = None, []
    if job_id:
        # A job of another bank is a 404 here: the API view decides that.
        report = read_api(request, ValidationView, loan_type=loan_type, job_id=job_id)
        for severity in SEVERITIES:
            rules = [rule for rule in report["rules"] if rule["severity"] == severity]
            if rules:
                groups.append((severity, rules))
    return _page(request, tenant, loan_type, "validation", report=report, groups=groups)


def _last_checked_job(tenant: str, loan_type: str) -> str | None:
    # NEDEN not simply the newest job: "nothing new at the bank" has no validation report.
    # NEDEN a query and not a page of the jobs API: there can be any number of such jobs on top.
    job = jobs_of(tenant, loan_type).filter(status__in=CHECKED).first()
    return str(job.id) if job else None


@require_GET
@tenant_page
def history(request, tenant, loan_type):
    listing = read_api(request, JobsView, loan_type=loan_type, **_given(request, "page"))
    return _page(request, tenant, loan_type, "history", listing=listing)


@require_GET
@tenant_page
def mappings(request, tenant, loan_type):
    listing = read_api(request, LlmMappingsView, **_given(request, "page"))
    return _page(request, tenant, loan_type, "mappings", listing=listing)


@tenant_page
def upload(request, tenant, loan_type):
    form = UploadForm()
    if request.method == "POST":
        form = UploadForm(request.POST, request.FILES)
        if form.is_valid() and _send_to_bank(request, form, tenant, loan_type):
            # NEDEN redirect: reloading the page must not send the files a second time.
            return redirect("dashboard:upload", loan_type=loan_type)
    limit = settings.MAX_UPLOAD_FILE_BYTES
    return _page(
        request, tenant, loan_type, "upload", form=form, max_bytes=limit, max_mib=limit // MIB
    )


def _send_to_bank(request, form: UploadForm, tenant: str, loan_type: str) -> bool:
    """Pass both files on to the bank; False if that failed (the reason is then in the form).

    NEDEN through our server and not from the browser to the bank: the browser would need the
    bank key.
    """
    bank = BankClient(settings.BANK_BASE_URL, settings.BANK_KEYS)
    try:
        with closing(bank):
            answer = bank.upload(tenant, loan_type, **form.cleaned_data)
    except (BankError, UploadRefused) as exc:
        reason = exc.reason if isinstance(exc, UploadRefused) else exc.code
        logger.warning("upload for %s/%s failed: %s", tenant, loan_type, reason)
        form.add_error(None, UPLOAD_ERRORS.get(reason, UPLOAD_ERRORS["BANK_UNAVAILABLE"]))
        return False
    messages.success(
        request,
        f"Dosyalar bankada sürüm {answer['version']} olarak yayımlandı "
        f"({answer['credit_rows']} kredi, {answer['payment_rows']} taksit satırı). "
        "Verileri buraya almak için senkronize edin.",
    )
    return True


@require_POST
@tenant_page
def sync(request, tenant, loan_type):
    _, existed = request_sync(tenant, loan_type)  # the same function as POST /api/sync
    if existed:
        messages.info(request, "Bu kredi türü için zaten açık bir iş vardı; o iş sürdürülüyor.")
    return redirect("dashboard:loans", loan_type=loan_type)


@require_GET
@tenant_page
def status(request, tenant, loan_type):
    """Only the job card; dashboard.js asks for it every 2 seconds while a job is active."""
    return render(request, "dashboard/_job.html", _current_state(request, tenant, loan_type))
