"""WP10: the worker loop: scanning, claiming, retrying, stopping (plan §4.3, cards K05, K18)."""

import os
import signal
from datetime import timedelta

import httpx
import pytest
from django.core.management import CommandError, call_command
from django.db import connection
from django.utils import timezone

from adapter import job_queue, sync
from adapter.job_queue import claim_next_job, open_job, request_sync
from adapter.management.commands import sync_worker
from adapter.models import DatasetState, SyncJob
from scripts.check_rust_real import resolve_binary
from tests.publish_helpers import running_job, slot_contents, slot_state
from tests.scenarios.factory import build_snapshot
from tests.sync_helpers import (
    INVALID,
    VALID,
    VALID_2,
    fake_bank,
    running_bank,
    second_connection,
    upload,
)

pytestmark = [
    pytest.mark.django_db(transaction=True, available_apps=["adapter"]),
    pytest.mark.usefixtures("seeded_db"),
    pytest.mark.skipif(resolve_binary() is None, reason="loan-normalizer binary not built"),
]


@pytest.fixture
def bank_url(tmp_path):
    with running_bank(tmp_path / "bank") as url:
        yield url


@pytest.fixture
def broken_bank(monkeypatch):
    """Every request of the worker gets 503. Returns the list of requested paths."""
    calls = []

    def handler(request):
        calls.append(request.url.path)
        return httpx.Response(503)

    monkeypatch.setattr(sync_worker, "BankClient", lambda *args: fake_bank(handler))
    return calls


def _poll():
    call_command("sync_worker", "--once")


def _jobs(tenant="BANK001", loan_type="RETAIL"):
    return list(
        SyncJob.objects.for_tenant(tenant).filter(loan_type=loan_type).order_by("created_at")
    )


def _statuses():
    return [job.status for job in _jobs()]


def _make_retry_due():
    DatasetState.unscoped.update(next_retry_at=timezone.now() - timedelta(seconds=1))


# ---- scanning ----------------------------------------------------------------------------
def test_worker_detects_new_version(bank_url):
    upload(bank_url, VALID)
    _poll()
    [job] = _jobs()
    assert (job.trigger, job.status, job.source_version) == ("SCHEDULED", "SUCCEEDED", 1)
    # the other five slots have nothing at the bank: no job and no failure for them
    assert SyncJob.unscoped.count() == 1


def test_new_version_visible_after_poll(bank_url):
    upload(bank_url, VALID)
    _poll()
    upload(bank_url, VALID_2)
    _poll()
    assert slot_state().active_version == 2
    assert {row[2] for row in slot_contents()["dw_fact_loan"]} == set(VALID_2.loan_ids)


def test_worker_skips_unchanged_version(bank_url):
    upload(bank_url, VALID)
    _poll()
    _poll()
    assert _statuses() == ["SUCCEEDED"]


def test_all_six_datasets_are_scanned(bank_url):
    slots = list(DatasetState.unscoped.values_list("tenant_id", "loan_type"))
    for tenant, loan_type in slots:
        upload(bank_url, build_snapshot(loan_type, 2), tenant, loan_type)
    _poll()
    done = SyncJob.unscoped.filter(status="SUCCEEDED").values_list("tenant_id", "loan_type")
    assert len(slots) == 6 and sorted(done) == sorted(slots)


def test_rejected_version_not_reprocessed_by_worker(bank_url):
    upload(bank_url, VALID)
    _poll()
    upload(bank_url, INVALID)
    _poll()
    _poll()
    assert _statuses() == ["SUCCEEDED", "REJECTED"]
    assert (slot_state().active_version, slot_state().last_processed_version) == (1, 2)


def test_manual_retry_reprocesses_rejected(bank_url):
    upload(bank_url, INVALID)
    _poll()
    _, existed = request_sync("BANK001", "RETAIL")
    _poll()
    assert not existed
    assert _statuses() == ["REJECTED", "REJECTED"]  # looked at again, not UNCHANGED


@pytest.mark.parametrize(("module", "name"), [(sync_worker, "newest_job"), (sync, "_process")])
def test_one_broken_dataset_does_not_stop_the_others(bank_url, monkeypatch, module, name):
    """Once the scan of BANK001 breaks, once its job."""
    upload(bank_url, VALID, "BANK001")
    upload(bank_url, VALID, "BANK002")
    original = getattr(module, name)

    def fail_for_bank001(first, *args):
        if getattr(first, "tenant_id", first) == "BANK001":
            raise RuntimeError("injected")
        return original(first, *args)

    monkeypatch.setattr(module, name, fail_for_bank001)
    _poll()
    assert slot_state("BANK001").active_version is None
    assert slot_state("BANK002").active_version == 1


# ---- failures and retries ----------------------------------------------------------------
def test_no_new_job_row_while_failed_open(broken_bank):
    for attempt in (1, 2, 3):
        _poll()
        [job] = _jobs()
        assert (job.status, job.error_code) == ("FAILED", "BANK_UNAVAILABLE")
        assert job.attempts == slot_state().failure_count == attempt
        _make_retry_due()
    assert SyncJob.unscoped.count() == 6  # one row per dataset, not 18


def test_failed_backoff_schedule(broken_bank):
    _poll()
    asked = len(broken_bank)
    _poll()  # 30 s are not over: neither a job nor a request to the bank
    assert _jobs()[0].attempts == 1
    assert len(broken_bank) == asked


def test_failed_version_retried_next_poll(bank_url, monkeypatch):
    upload(bank_url, VALID)
    with monkeypatch.context() as patch:
        patch.setattr(
            sync_worker, "BankClient", lambda *a: fake_bank(lambda r: httpx.Response(500))
        )
        _poll()
    [failed] = _jobs()
    _make_retry_due()
    _poll()
    [job] = _jobs()
    assert job.pk == failed.pk
    assert (job.status, job.attempts, job.error_code) == ("SUCCEEDED", 2, None)
    assert (job.error_message, slot_state().failure_count) == (None, 0)


def test_manual_sync_skips_the_backoff_on_the_same_row(broken_bank):
    _poll()
    assert slot_state().next_retry_at > timezone.now()
    job, existed = request_sync("BANK001", "RETAIL")
    assert (job.pk, job.status, job.trigger, existed) == (_jobs()[0].pk, "QUEUED", "MANUAL", True)
    assert (job.error_code, job.error_message, job.finished_at) == (None, None, None)
    _poll()
    assert _jobs()[0].attempts == 2


def test_manual_sync_on_a_failed_scheduled_row_may_retry_a_rejected_version(bank_url, monkeypatch):
    upload(bank_url, INVALID)
    _poll()  # version 1 rejected
    with monkeypatch.context() as patch:
        patch.setattr(
            sync_worker, "BankClient", lambda *a: fake_bank(lambda r: httpx.Response(500))
        )
        _poll()  # then the bank is down: a SCHEDULED row is FAILED
    request_sync("BANK001", "RETAIL")
    _poll()
    assert _statuses() == ["REJECTED", "REJECTED"]


def test_reaper_marks_abandoned(bank_url):
    dead = running_job("BANK001", "RETAIL")
    upload(bank_url, VALID)
    _poll()
    dead.refresh_from_db()
    assert (dead.status, dead.error_code) == ("FAILED", "ABANDONED")
    _make_retry_due()
    _poll()
    dead.refresh_from_db()
    assert dead.status == "SUCCEEDED"


# ---- claiming ----------------------------------------------------------------------------
def test_two_workers_never_claim_the_same_job(monkeypatch):
    """The second connection claims while the first one is between its SELECT and its COMMIT."""
    first, second = (open_job("BANK001", t, "MANUAL") for t in ("RETAIL", "COMMERCIAL"))
    original = job_queue.transition
    with second_connection() as other:

        def lock_first(job, *args, **kwargs):
            # A blocked claim would wait here forever; the timeout turns that into a failure.
            other.execute("SET lock_timeout = '500ms'")
            row = other.execute(
                "SELECT id FROM ctl_sync_job WHERE status = 'QUEUED' "
                "ORDER BY created_at LIMIT 1 FOR UPDATE SKIP LOCKED"
            ).fetchone()
            assert row[0] == second.pk  # our row is locked, the other worker takes the next
            return original(job, *args, **kwargs)

        monkeypatch.setattr(job_queue, "transition", lock_first)
        assert claim_next_job().pk == first.pk
        monkeypatch.setattr(job_queue, "transition", original)

        # And the other way round: `other` still holds the second job, so nothing is left for us.
        with connection.cursor() as cur:
            cur.execute("SET lock_timeout = '500ms'")
            try:
                assert claim_next_job() is None
            finally:
                cur.execute("RESET lock_timeout")
        other.rollback()
    assert claim_next_job().pk == second.pk
    assert claim_next_job() is None


# ---- the process -------------------------------------------------------------------------
def test_worker_refuses_to_start_without_binary(settings):
    settings.LOAN_NORMALIZER_BIN = "/nonexistent/loan-normalizer"
    with pytest.raises(CommandError, match="no Python fallback"):
        _poll()


@pytest.fixture
def restore_signals():
    saved = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT)}
    yield
    for signum, handler in saved.items():
        signal.signal(signum, handler)


def test_sigterm_finishes_the_job_and_stops(bank_url, monkeypatch, restore_signals):
    upload(bank_url, VALID, "BANK001")
    upload(bank_url, VALID, "BANK002")
    request_sync("BANK001", "RETAIL")
    request_sync("BANK002", "RETAIL")
    original = sync_worker.run_job

    def sigterm_then_run(job, bank):
        os.kill(os.getpid(), signal.SIGTERM)
        original(job, bank)

    monkeypatch.setattr(sync_worker, "run_job", sigterm_then_run)
    call_command("sync_worker", "--interval", "30")  # returns: the loop has ended
    # The running job was completed; the second one stays queued for the next start.
    assert sorted(SyncJob.unscoped.values_list("status", flat=True)) == ["QUEUED", "SUCCEEDED"]


def test_worker_survives_a_failed_round(bank_url, monkeypatch, restore_signals):
    """E.g. the database went away while the result was written: the job is still RUNNING."""
    upload(bank_url, VALID)
    original = sync_worker.run_job
    rounds = []

    def crash_once(job, bank):
        rounds.append(job.pk)
        if len(rounds) == 1:
            raise ConnectionError("database is gone")
        original(job, bank)
        os.kill(os.getpid(), signal.SIGTERM)

    pauses = []

    def pause_without_waiting(self, seconds):
        pauses.append(seconds)
        self.stopping = self.stopping or len(pauses) > 20  # a broken worker must not loop forever

    monkeypatch.setattr(sync_worker, "run_job", crash_once)
    monkeypatch.setattr(sync_worker.Command, "_pause", pause_without_waiting)
    monkeypatch.setattr(job_queue, "FIRST_RETRY_S", 0)
    call_command("sync_worker", "--interval", "0")
    [job] = _jobs()
    assert (job.status, job.attempts) == ("SUCCEEDED", 2)  # reaped, then retried on its row
