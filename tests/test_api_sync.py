"""WP10: POST /api/sync and GET /api/sync/{job_id} (plan §7.1, §7.2)."""

import threading
import uuid

import pytest
from django.core.management import call_command
from django.db import connection
from rest_framework.test import APIClient

from adapter import job_queue, sync
from adapter.job_queue import claim_next_job, fail_job, open_job, requeue
from adapter.keys import generate_api_key
from adapter.models import DatasetState, SyncJob, Tenant, ValidationSummary
from adapter.normalizer import ProcessorError
from scripts.check_rust_real import resolve_binary
from tests.publish_helpers import running_job
from tests.sync_helpers import INVALID, VALID, running_bank, upload

# NEDEN more than ["adapter"]: the request goes through Django's auth and session middleware.
APPS = ["adapter", "django.contrib.auth", "django.contrib.contenttypes", "django.contrib.sessions"]

pytestmark = [
    pytest.mark.django_db(transaction=True, available_apps=APPS),
    pytest.mark.usefixtures("seeded_db"),
    pytest.mark.skipif(resolve_binary() is None, reason="loan-normalizer binary not built"),
]


@pytest.fixture
def bank_url(tmp_path):
    with running_bank(tmp_path / "bank") as url:
        yield url


def _client(tenant="BANK001"):
    client = APIClient()
    client.credentials(HTTP_X_API_KEY=generate_api_key(Tenant.objects.get(pk=tenant), "test"))
    return client


def _post(client, path="/api/sync", **body):
    return client.post(path, {"loan_type": "RETAIL"} | body, format="json")


def _sync(client):
    """POST, one worker round, GET: what a user of the API does."""
    posted = _post(client).json()
    call_command("sync_worker", "--once")
    return client.get(posted["status_url"]).json()


# ---- POST /api/sync ----------------------------------------------------------------------
@pytest.mark.parametrize("path", ["/api/sync", "/api/sync/"])
def test_sync_contract_exact_path(path):
    response = _post(_client(), path, tenant_id="BANK001")
    job = SyncJob.unscoped.get()
    assert response.status_code == 202  # not a redirect, with or without the slash
    assert response.json() == {
        "job_id": str(job.pk),
        "tenant_id": "BANK001",
        "loan_type": "RETAIL",
        "status": "QUEUED",
        "deduplicated": False,
        "status_url": f"/api/sync/{job.pk}",
    }
    assert job.trigger == "MANUAL"


def test_second_post_returns_the_active_job():
    client = _client()
    first, second = _post(client).json(), _post(client).json()
    assert second == first | {"deduplicated": True}
    claim_next_job()
    third = _post(client).json()
    assert (third["job_id"], third["status"]) == (first["job_id"], "RUNNING")
    assert SyncJob.unscoped.count() == 1
    # other slots are independent
    assert _post(client, loan_type="COMMERCIAL").json()["deduplicated"] is False
    assert _post(_client("BANK002")).json()["deduplicated"] is False


def test_concurrent_sync_same_partition():
    clients = [_client() for _ in range(8)]
    barrier = threading.Barrier(len(clients))
    answers = []

    def post(client):
        try:
            barrier.wait()
            answers.append(_post(client))
        finally:
            connection.close()

    threads = [threading.Thread(target=post, args=[client]) for client in clients]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert [r.status_code for r in answers] == [202] * 8
    assert len({r.json()["job_id"] for r in answers}) == 1
    assert sorted(r.json()["deduplicated"] for r in answers) == [False] + [True] * 7
    assert SyncJob.unscoped.count() == 1


def test_post_after_failure_uses_the_same_row_now():
    client = _client()
    first = _post(client).json()
    fail_job(claim_next_job(), "BANK_UNAVAILABLE")  # next automatic attempt in 30 s
    again = _post(client).json()
    assert again == first | {"deduplicated": True}
    assert claim_next_job().attempts == 2


def test_post_turns_a_waiting_scheduled_job_into_a_manual_one():
    waiting = open_job("BANK001", "RETAIL", "SCHEDULED")
    answer = _post(_client()).json()
    assert (answer["job_id"], answer["deduplicated"]) == (str(waiting.pk), True)
    # MANUAL matters: only then may the job load a version that was rejected before.
    assert claim_next_job().trigger == "MANUAL"


@pytest.mark.parametrize("newest", ["FAILED", "QUEUED"])
def test_post_loses_the_race_against_the_worker(monkeypatch, newest):
    """Between our look at the newest job and our write, the worker takes that job."""
    job = open_job("BANK001", "RETAIL", "SCHEDULED")
    if newest == "FAILED":
        fail_job(claim_next_job(), "BANK_UNAVAILABLE")
    original = job_queue.newest_job

    def worker_is_faster(*slot):
        monkeypatch.setattr(job_queue, "newest_job", original)
        seen = original(*slot)
        if newest == "FAILED":
            requeue(seen, "SCHEDULED")
        claim_next_job()
        return seen

    monkeypatch.setattr(job_queue, "newest_job", worker_is_faster)
    answer = _post(_client())
    assert answer.status_code == 202
    assert answer.json()["job_id"] == str(job.pk)
    assert (answer.json()["status"], answer.json()["deduplicated"]) == ("RUNNING", True)


def test_post_is_not_lost_when_the_scan_fails_at_the_same_moment(monkeypatch):
    """The scan records another failed attempt between our look at the job and our write."""
    open_job("BANK001", "RETAIL", "SCHEDULED")
    fail_job(claim_next_job(), "BANK_UNAVAILABLE")
    original = job_queue.newest_job

    def scan_is_faster(*slot):
        monkeypatch.setattr(job_queue, "newest_job", original)
        seen = original(*slot)
        job_queue.record_failed_scan(*slot, "BANK_UNAVAILABLE")
        return seen

    monkeypatch.setattr(job_queue, "newest_job", scan_is_faster)
    answer = _post(_client())
    assert (answer.status_code, answer.json()["status"]) == (202, "QUEUED")


def test_tenant_without_state_rows_can_sync(bank_url):
    DatasetState.unscoped.filter(tenant_id="BANK001").delete()
    upload(bank_url, VALID)
    assert _sync(_client())["status"] == "SUCCEEDED"


def test_job_is_visible_without_a_state_row():
    client = _client()
    url = _post(client).json()["status_url"]
    DatasetState.unscoped.filter(tenant_id="BANK001").delete()
    response = client.get(url)
    assert (response.status_code, response.json()["active_version"]) == (200, None)


def test_foreign_tenant_403_and_no_job():
    response = _post(_client("BANK001"), tenant_id="BANK002")
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "TENANT_FORBIDDEN"
    assert not SyncJob.unscoped.exists()


@pytest.mark.parametrize("body", [{}, {"loan_type": "retail"}, {"loan_type": ["RETAIL"]}, []])
def test_invalid_loan_type_400(body):
    response = _client().post("/api/sync", body, format="json")
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "INVALID_REQUEST"
    assert not SyncJob.unscoped.exists()


def test_no_credential_401():
    assert _post(APIClient()).status_code == 401
    assert APIClient().get(f"/api/sync/{uuid.uuid4()}").status_code == 401


# ---- GET /api/sync/{job_id} --------------------------------------------------------------
def test_job_status_and_foreign_404():
    owner = _client("BANK001")
    url = _post(owner).json()["status_url"]
    assert owner.get(url).json()["status"] == "QUEUED"

    foreign = _client("BANK002").get(url)
    unknown = _client("BANK002").get(f"/api/sync/{uuid.uuid4()}")
    assert foreign.status_code == unknown.status_code == 404
    errors = [r.json()["error"] | {"request_id": None} for r in (foreign, unknown)]
    assert errors[0] == errors[1]  # the answer does not tell that the job exists
    assert owner.get("/api/sync/not-a-uuid").status_code == 404


def test_rejected_job_reports_rules_and_kept_data(bank_url):
    client = _client()
    upload(bank_url, VALID)
    accepted = _sync(client)
    assert (accepted["status"], accepted["active_version"]) == ("SUCCEEDED", 1)
    assert accepted["previous_data_preserved"] is False
    assert accepted["counts"] == {"credit": 3, "payment": 6}

    upload(bank_url, INVALID)
    rejected = _sync(client)
    assert (rejected["status"], rejected["stage"]) == ("REJECTED", None)
    assert (rejected["source_version"], rejected["active_version"]) == (2, 1)
    assert rejected["previous_data_preserved"] is True
    assert rejected["engine"] == "rust" and rejected["engine_version"]
    assert {"fetch", "normalize"} <= set(rejected["timings_ms"])
    validation = rejected["validation"]
    assert validation["errors"] == 1
    rule = validation["rules"][0]
    assert (rule["rule_id"], rule["severity"], rule["file"]) == ("N003", "ERROR", "payment")
    assert rule["count"] == 1 and rule["samples"][0]["value"] == "20250230"


def test_only_warnings_are_counted_as_warnings():
    job = running_job("BANK001", "RETAIL")
    for rule, severity in (("N002", "FIX"), ("X016", "WARNING"), ("X003", "ERROR")):
        ValidationSummary.unscoped.create(
            job=job,
            tenant_id="BANK001",
            loan_type="RETAIL",
            rule_id=rule,
            severity=severity,
            file="payment",
            count=5,
        )
    validation = _client().get(f"/api/sync/{job.pk}").json()["validation"]
    assert (validation["errors"], validation["warnings"], len(validation["rules"])) == (1, 1, 3)


def test_first_snapshot_rejected_has_no_previous_data(bank_url):
    upload(bank_url, INVALID)
    job = _sync(_client())
    assert (job["status"], job["active_version"]) == ("REJECTED", None)
    assert job["previous_data_preserved"] is False


def test_failed_job_shows_only_a_safe_message(bank_url, monkeypatch):
    def crash(*args, **kwargs):
        raise ProcessorError("loan-normalizer exit 101: customer CUST_SECRET 98940.00")

    monkeypatch.setattr(sync, "run_normalizer", crash)
    upload(bank_url, VALID)
    client = _client()
    posted = _post(client).json()
    call_command("sync_worker", "--once")
    response = client.get(posted["status_url"])
    assert response.json()["error_code"] == "PROCESSOR_ERROR"
    assert response.json()["error_message"] == "loan-normalizer stopped with an error."
    assert "CUST_SECRET" not in response.content.decode()
