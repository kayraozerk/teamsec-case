"""WP10: one job from start to end; every row of plan §4.6 has its status and error code."""

import logging
import tempfile
from datetime import timedelta

import httpx
import pytest
from django.db import connection
from django.utils import timezone

from adapter import job_queue, sync, warehouse
from adapter.bank_client import BankClient, BankError
from adapter.failures import MESSAGES
from adapter.job_queue import (
    claim_next_job,
    fail_job,
    open_job,
    reap_abandoned,
    request_sync,
)
from adapter.jobs import IllegalTransition, transition
from adapter.models import DatasetState, SyncJob, SyncStage, SyncStatus, ValidationSummary
from adapter.normalizer import NormalizerError, ProcessorError, ProcessorTimeout
from scripts.check_rust_real import resolve_binary
from tests.publish_helpers import running_job, slot_contents, slot_state
from tests.sync_helpers import (
    INVALID,
    VALID,
    VALID_2,
    fake_bank,
    run_new_job,
    second_connection,
    snapshot_handler,
)

pytestmark = [
    pytest.mark.django_db(transaction=True, available_apps=["adapter"]),
    pytest.mark.usefixtures("seeded_db"),
    pytest.mark.skipif(resolve_binary() is None, reason="loan-normalizer binary not built"),
]


@pytest.fixture(autouse=True)
def temp_root(tmp_path, monkeypatch):
    """After every test, whatever the outcome was: no job folder is left on the disk."""
    root = tmp_path / "temp"
    root.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(root))
    yield root
    assert list(root.glob("*/*")) == []  # only the empty parent folder may stay


def _bank(snapshot, version, csv_response=None, calls=None):
    return fake_bank(snapshot_handler(snapshot, version, csv_response, calls))


@pytest.fixture
def v1_live():
    """Version 1 is live; returns the warehouse contents to compare with later."""
    assert run_new_job(_bank(VALID, 1)).status == "SUCCEEDED"
    return slot_contents()


def _before(monkeypatch, name, action):
    """Run `action()` just before sync.py calls its function `name`."""
    original = getattr(sync, name)

    def wrapper(*args, **kwargs):
        action()
        return original(*args, **kwargs)

    monkeypatch.setattr(sync, name, wrapper)


def _assert_failed(job, code):
    assert (job.status, job.error_code, job.stage) == ("FAILED", code, None)
    assert job.error_message == MESSAGES[code]
    assert job.finished_at is not None


# ---- transitions -------------------------------------------------------------------------
def test_illegal_transition_rejected():
    job = running_job("BANK001", "RETAIL")
    with pytest.raises(IllegalTransition):
        transition(job, SyncStatus.QUEUED, SyncStatus.RUNNING)
    transition(job, SyncStatus.RUNNING, SyncStatus.SUCCEEDED)
    with pytest.raises(IllegalTransition):
        transition(job, SyncStatus.RUNNING, SyncStatus.FAILED)
    job.refresh_from_db()
    assert job.status == "SUCCEEDED"


# ---- SUCCEEDED / UNCHANGED ---------------------------------------------------------------
def test_successful_job_saves_its_details(monkeypatch):
    stages = []

    def note_stage():
        stages.append(SyncJob.unscoped.values_list("stage", flat=True).get())

    _before(monkeypatch, "_normalize", note_stage)
    _before(monkeypatch, "_engine_and_counts", note_stage)
    _before(monkeypatch, "publish", note_stage)
    job = run_new_job(_bank(VALID, 4))

    assert (job.status, job.stage, job.source_version, job.attempts) == ("SUCCEEDED", None, 4, 1)
    assert job.counts == {"credit": 3, "payment": 6}
    assert set(job.timings) == {"fetch", "normalize", "publish"}
    assert job.engine == "rust" and job.engine_version
    # one call per file, then the check of the reports, then publish()
    assert stages == [
        SyncStage.NORMALIZING,
        SyncStage.NORMALIZING,
        SyncStage.NORMALIZING,
        SyncStage.PUBLISHING,
    ]
    state = slot_state()
    assert (state.active_version, state.last_seen_version) == (4, 4)
    assert set(state.content_sha256) == {"credit", "payment"}


def test_both_files_come_from_the_same_version():
    calls = []
    run_new_job(_bank(VALID, 7, calls=calls))
    assert calls == [
        "/bank/BANK001/RETAIL/current/manifest",
        "/bank/BANK001/RETAIL/snapshots/7/credit.csv",
        "/bank/BANK001/RETAIL/snapshots/7/payment.csv",
    ]


def test_same_version_is_not_downloaded_again(v1_live):
    calls = []
    job = run_new_job(_bank(VALID, 1, calls=calls))
    assert (job.status, job.error_code, job.source_version) == ("UNCHANGED", None, 1)
    assert calls == ["/bank/BANK001/RETAIL/current/manifest"]
    assert slot_contents() == v1_live


def test_nothing_published_yet_is_unchanged():
    job = run_new_job(fake_bank(lambda request: httpx.Response(404)))
    assert (job.status, job.error_code) == ("UNCHANGED", "NO_SNAPSHOT")
    assert slot_state().failure_count == 0


def test_stale_job_is_unchanged(v1_live, monkeypatch):
    newer = DatasetState.unscoped.filter(tenant_id="BANK001", loan_type="RETAIL")
    _before(monkeypatch, "publish", lambda: newer.update(active_version=9))
    job = run_new_job(_bank(VALID_2, 2))
    assert (job.status, job.error_code) == ("UNCHANGED", "STALE")
    assert slot_contents() == v1_live


# ---- REJECTED ----------------------------------------------------------------------------
def test_rust_errors_reject_with_one_report_for_both_files(v1_live, monkeypatch):
    monkeypatch.setattr(sync, "publish", lambda *a, **k: pytest.fail("must not be called"))
    broken = VALID.credit.replace(b"20250101", b"20250230")
    snapshot = type(VALID)(broken, INVALID.payment, VALID.loan_ids)
    job = run_new_job(_bank(snapshot, 2))

    assert (job.status, job.error_code, job.counts["credit"]) == ("REJECTED", None, 3)
    found = ValidationSummary.unscoped.filter(job=job, rule_id="N003")
    # credit has 3 bad dates, payment has 1: a swapped report order would show here
    assert dict(found.values_list("file", "count")) == {"credit": 3, "payment": 1}
    state = slot_state()
    assert (state.active_version, state.last_processed_version) == (1, 2)
    assert slot_contents() == v1_live


def test_sql_errors_reject_after_rollback(v1_live):
    orphan = b"GHOST;1;;20250401;100;100;0;0;0;A;100;0;0;0\r\n"
    snapshot = type(VALID)(VALID.credit, VALID.payment + orphan, VALID.loan_ids)
    job = run_new_job(_bank(snapshot, 2))
    assert job.status == "REJECTED"
    assert ValidationSummary.unscoped.filter(job=job, rule_id="X003").exists()
    assert slot_contents() == v1_live


def test_manual_retry_reprocesses_rejected():
    assert run_new_job(_bank(INVALID, 2), "SCHEDULED").status == "REJECTED"
    # e.g. the contract was extended meanwhile: the same version is good now
    assert run_new_job(_bank(VALID, 2), "SCHEDULED").status == "UNCHANGED"
    assert run_new_job(_bank(VALID, 2), "MANUAL").status == "SUCCEEDED"
    assert slot_state().active_version == 2


# ---- FAILED: the bank --------------------------------------------------------------------
def _timeout(request):
    raise httpx.ReadTimeout("too slow")


def test_bank_timeout_preserves_snapshot(v1_live):
    job = run_new_job(fake_bank(_timeout))
    _assert_failed(job, "BANK_UNAVAILABLE")
    assert slot_contents() == v1_live
    state = slot_state()
    assert (state.active_version, state.last_processed_version) == (1, 1)
    assert state.failure_count == 1


def test_bank_auth_error_no_retry(v1_live):
    calls = []
    job = run_new_job(fake_bank(lambda r: calls.append(1) or httpx.Response(403)))
    _assert_failed(job, "BANK_AUTH")
    assert len(calls) == 1
    assert slot_contents() == v1_live


def test_bank_partial_response_is_rejected(v1_live):
    job = run_new_job(_bank(VALID_2, 2, lambda body: httpx.Response(200, content=body[:-9])))
    _assert_failed(job, "TRUNCATED_PAYLOAD")
    assert "fetch" in job.timings
    assert slot_contents() == v1_live


def test_version_gone(v1_live):
    job = run_new_job(_bank(VALID_2, 2, lambda body: httpx.Response(404)))
    _assert_failed(job, "VERSION_GONE")
    assert slot_contents() == v1_live


# ---- FAILED: our side --------------------------------------------------------------------
@pytest.mark.parametrize(
    ("error", "code"),
    [
        (ProcessorError("exit 101: panicked at CUST_SECRET"), "PROCESSOR_ERROR"),
        (ProcessorTimeout("exceeded 600s: CUST_SECRET"), "PROCESSOR_TIMEOUT"),
        (OSError("no space left: CUST_SECRET"), "STORAGE_ERROR"),
        (RuntimeError("bug near CUST_SECRET"), "INTERNAL_ERROR"),
    ],
)
def test_error_message_never_holds_data(monkeypatch, caplog, error, code):
    def fail(*args, **kwargs):
        raise error

    monkeypatch.setattr(sync, "run_normalizer", fail)
    job = run_new_job(_bank(VALID, 1))
    _assert_failed(job, code)
    assert "CUST_SECRET" not in str(SyncJob.unscoped.values().get())
    # The log says which job, what and where, but not the text of the exception.
    assert "CUST_SECRET" not in caplog.text
    assert f"job {job.pk} failed with {code}: {type(error).__name__} at " in caplog.text


def test_database_detail_is_logged_at_debug_level_only(monkeypatch, caplog):
    def quote_a_cell():
        with connection.cursor() as cur:
            cur.execute("SELECT 'CUST_SECRET'::int")

    monkeypatch.setattr(warehouse, "_after_delete_hook", quote_a_cell)
    _assert_failed(run_new_job(_bank(VALID, 1)), "STORAGE_ERROR")
    assert "DataError <- InvalidTextRepresentation at test_sync_state.py:" in caplog.text
    assert "CUST_SECRET" not in caplog.text

    with caplog.at_level(logging.DEBUG, logger="adapter.sync"):
        run_new_job(_bank(VALID, 1))
    assert "CUST_SECRET" in caplog.text


def test_debug_logging_never_shows_request_headers(caplog):
    with caplog.at_level(logging.DEBUG):  # httpcore would log them, with the bank key
        assert not logging.getLogger("httpcore.http11").isEnabledFor(logging.DEBUG)


def test_every_error_code_has_a_message():
    def subclasses(cls):
        return {cls}.union(*(subclasses(sub) for sub in cls.__subclasses__()))

    codes = {cls.code for cls in subclasses(BankError) | subclasses(NormalizerError)}
    assert codes <= set(MESSAGES)


def test_database_error_is_storage_error(v1_live, monkeypatch):
    def fail_after_delete():
        with connection.cursor() as cur:
            cur.execute("SELECT 1/0")

    monkeypatch.setattr(warehouse, "_after_delete_hook", fail_after_delete)
    _assert_failed(run_new_job(_bank(VALID_2, 2)), "STORAGE_ERROR")
    assert slot_contents() == v1_live


@pytest.mark.parametrize(
    ("snapshot", "blocked_step"), [(VALID_2, "publish"), (INVALID, "record_rejection")]
)
def test_lock_timeout_never_leaves_the_job_running(v1_live, monkeypatch, snapshot, blocked_step):
    monkeypatch.setattr(warehouse, "LOCK_TIMEOUT", "100ms")
    monkeypatch.setattr(job_queue, "LOCK_TIMEOUT", "100ms")
    with second_connection() as other:
        lock = "SELECT 1 FROM ctl_dataset_state WHERE tenant_id = 'BANK001' FOR UPDATE"
        _before(monkeypatch, blocked_step, lambda: other.execute(lock))
        job = run_new_job(_bank(snapshot, 2))
        # Even the backoff could not be written, because the same row is still locked.
        _assert_failed(job, "LOCK_TIMEOUT")
        other.rollback()
    assert slot_contents() == v1_live
    assert not ValidationSummary.unscoped.filter(job=job).exists()
    assert slot_state().last_processed_version == 1  # so version 2 is tried again


@pytest.mark.parametrize("moment", ["inside publish", "between two steps"])
def test_lost_database_connection_is_recorded(v1_live, monkeypatch, moment):
    def kill_our_connection():
        with connection.cursor() as cur:
            cur.execute("SELECT pg_backend_pid()")
            pid = cur.fetchone()[0]
        with second_connection() as other:
            other.execute("SELECT pg_terminate_backend(%s, 5000)", [pid])

    if moment == "inside publish":
        monkeypatch.setattr(warehouse, "_after_delete_hook", kill_our_connection)
    else:
        _before(monkeypatch, "_engine_and_counts", kill_our_connection)
    _assert_failed(run_new_job(_bank(VALID_2, 2)), "STORAGE_ERROR")
    assert slot_contents() == v1_live


def test_job_closed_by_someone_else_stops_quietly(v1_live, monkeypatch):
    def reap():
        fail_job(SyncJob.unscoped.get(status="RUNNING"), "ABANDONED")

    _before(monkeypatch, "publish", reap)
    job = run_new_job(_bank(VALID_2, 2))
    _assert_failed(job, "ABANDONED")  # not overwritten by the job that lost
    assert slot_contents() == v1_live


def test_reaped_job_stops_before_the_next_step(v1_live, monkeypatch):
    """Not only publish() notices it: no Rust run for a job that is no longer ours."""
    monkeypatch.setattr(sync, "run_normalizer", lambda *a: pytest.fail("must not run"))
    original = BankClient.download

    def reap_then_download(self, *args):
        for running in SyncJob.unscoped.filter(status="RUNNING"):
            fail_job(running, "ABANDONED")
        return original(self, *args)

    monkeypatch.setattr(BankClient, "download", reap_then_download)
    _assert_failed(run_new_job(_bank(VALID_2, 2)), "ABANDONED")


# ---- two attempts on the same row --------------------------------------------------------
def _second_attempt():
    """What happens when a worker is wrongly taken for dead: reaped, asked for again, claimed."""
    reap_abandoned()
    request_sync("BANK001", "RETAIL")
    return claim_next_job()


def test_old_attempt_cannot_publish_under_the_new_one(v1_live, monkeypatch):
    attempts = []
    _before(monkeypatch, "publish", lambda: attempts.append(_second_attempt()))
    old = run_new_job(_bank(VALID_2, 2))
    [new] = attempts
    assert (new.pk, new.attempts) == (old.pk, 2)
    assert (old.status, old.stage, old.timings) == ("RUNNING", "FETCHING", {})  # untouched
    assert slot_contents() == v1_live


def test_old_attempt_cannot_fail_the_new_one(v1_live, monkeypatch):
    def fail_after_takeover(*args):
        _second_attempt()
        raise ProcessorError("the old attempt breaks")

    monkeypatch.setattr(sync, "run_normalizer", fail_after_takeover)
    job = run_new_job(_bank(VALID_2, 2))
    assert (job.status, job.attempts, job.error_code) == ("RUNNING", 2, None)


# ---- unusual states of a slot ------------------------------------------------------------
def test_manifest_404_with_live_data_is_a_failure(v1_live):
    job = run_new_job(fake_bank(lambda request: httpx.Response(404)))
    _assert_failed(job, "VERSION_GONE")
    assert slot_contents() == v1_live


def test_missing_state_row_does_not_break_the_worker():
    DatasetState.unscoped.filter(tenant_id="BANK001").delete()
    _assert_failed(run_new_job(_bank(VALID, 1)), "INTERNAL_ERROR")


# ---- backoff -----------------------------------------------------------------------------
def test_failures_wait_longer_and_success_resets():
    waits = []
    for _ in range(7):
        open_job("BANK001", "RETAIL", "MANUAL")
        before = timezone.now()
        fail_job(claim_next_job(), "BANK_UNAVAILABLE")
        waits.append(round((slot_state().next_retry_at - before) / timedelta(seconds=1)))
    assert waits == [30, 60, 120, 240, 480, 600, 600]

    run_new_job(_bank(VALID, 1))
    assert (slot_state().failure_count, slot_state().next_retry_at) == (0, None)


def test_unchanged_resets_the_backoff(v1_live):
    run_new_job(fake_bank(_timeout))
    assert slot_state().failure_count == 1
    assert run_new_job(_bank(VALID, 1)).status == "UNCHANGED"
    assert (slot_state().failure_count, slot_state().next_retry_at) == (0, None)
