"""WP09a: publish() replaces one slot completely or changes nothing (plan §4.4, §4.6)."""

import logging

import psycopg
import pytest
from django.db import DatabaseError, IntegrityError, OperationalError, connection, transaction
from django.utils import timezone

from adapter import warehouse
from adapter.findings import Finding
from adapter.jobs import IllegalTransition, transition
from adapter.models import (
    DatasetState,
    FactInstallment,
    FactLoan,
    SyncJob,
    SyncStatus,
    ValidationSummary,
)
from adapter.warehouse import RejectSnapshot, StaleSnapshot, publish, record_rejection
from scripts.check_rust_real import resolve_binary
from tests.publish_helpers import (
    CLEAN,
    loan,
    normalize,
    plan,
    publish_rows,
    running_job,
    slot_contents,
    slot_state,
    write_csv,
)
from tests.scenarios.factory import build_snapshot

pytestmark = [
    pytest.mark.django_db(transaction=True, available_apps=["adapter"]),
    pytest.mark.usefixtures("seeded_db"),
]

V1 = ([loan("OLD1"), loan("OLD2")], plan("OLD1") + plan("OLD2"))
V2 = ([loan("NEW1", original_loan_amount="2000.00")], plan("NEW1", principal_component="1000.00"))
ORPHAN = ([loan("NEW1")], plan("NEW1") + plan("GHOST", [1]))


def _second_connection(**options) -> psycopg.Connection:
    """NEDEN not Django's connection: MVCC and locks only matter between two connections."""
    params = connection.get_connection_params()
    keys = ("host", "port", "dbname", "user", "password")
    return psycopg.connect(**{k: params[k] for k in keys if k in params}, **options)


def _loan_ids(tenant="BANK001", loan_type="RETAIL"):
    rows = FactLoan.objects.for_tenant(tenant).filter(loan_type=loan_type)
    return set(rows.values_list("loan_account_number", flat=True))


def _installment_loans(tenant="BANK001", loan_type="RETAIL"):
    rows = FactInstallment.objects.for_tenant(tenant).filter(loan_type=loan_type)
    return sorted(rows.values_list("loan_account_number", flat=True))


# ---- replacing ---------------------------------------------------------------------------
def test_publish_replaces_slot(tmp_path):
    publish_rows(tmp_path, 1, *V1)
    job = running_job("BANK001", "RETAIL")
    result = publish_rows(tmp_path, 2, *V2, job=job)

    assert result.row_counts == {"credit": 1, "payment": 2}
    assert _loan_ids() == {"NEW1"}  # not OLD1, OLD2, NEW1
    assert _installment_loans() == ["NEW1", "NEW1"]
    row = FactLoan.unscoped.get()
    assert (str(row.original_loan_amount), row.source_version) == ("2000.00", 2)
    assert row.batch_job_id == job.pk

    state = slot_state()
    assert (state.active_version, state.last_processed_version) == (2, 2)
    assert (state.active_job_id, state.last_result) == (job.pk, "SUCCEEDED")
    assert state.row_counts == {"credit": 1, "payment": 2} and state.published_at is not None
    job.refresh_from_db()
    assert (job.status, job.stage, job.counts) == ("SUCCEEDED", None, state.row_counts)
    assert job.finished_at is not None


def test_credit_and_payment_swap_together(tmp_path):
    publish_rows(tmp_path, 1, *V1)
    assert set(_installment_loans()) == _loan_ids() == {"OLD1", "OLD2"}
    publish_rows(tmp_path, 2, *V2)
    assert set(_installment_loans()) == _loan_ids() == {"NEW1"}


def test_other_slots_untouched(tmp_path):
    # The same loan ids everywhere: a DELETE without a tenant or type filter would show.
    others = [("BANK002", "RETAIL"), ("BANK001", "COMMERCIAL")]
    publish_rows(tmp_path, 1, *V1)
    for tenant, loan_type in others:
        publish_rows(tmp_path, 1, *V1, tenant=tenant, loan_type=loan_type)
    before = [slot_contents(*slot) for slot in others]
    assert all(len(contents["dw_fact_loan"]) == 2 for contents in before)

    publish_rows(tmp_path, 2, *V2)

    assert [slot_contents(*slot) for slot in others] == before
    assert [slot_state(*slot).active_version for slot in others] == [1, 1]


def test_profile_replaced_with_publish(tmp_path):
    publish_rows(tmp_path, 1, *V1)
    publish_rows(tmp_path, 2, *V2)
    with connection.cursor() as cur:
        cur.execute(
            "SELECT row_count, max_value, snapshot_version FROM dw_field_profile "
            "WHERE tenant_id = 'BANK001' AND field = 'original_loan_amount'"
        )
        assert cur.fetchall() == [(1, "2000.00", 2)]
        cur.execute("SELECT DISTINCT snapshot_version FROM dw_field_profile")
        assert cur.fetchall() == [(2,)]


# ---- failures keep the old snapshot --------------------------------------------------------
def test_rollback_after_delete(tmp_path, monkeypatch):
    publish_rows(tmp_path, 1, *V1)
    before, job = slot_contents(), running_job("BANK001", "RETAIL")
    seen = []

    def fail_after_delete():
        seen.append(slot_contents()["dw_fact_loan"])  # same connection: the rows are gone here
        raise RuntimeError("injected failure")

    monkeypatch.setattr(warehouse, "_after_delete_hook", fail_after_delete)
    with pytest.raises(RuntimeError, match="injected"):
        publish_rows(tmp_path, 2, *V2, job=job)

    assert seen == [[]]  # proves the failure really happened after the DELETE
    assert slot_contents() == before  # every value of every row, not only the row count
    assert slot_state().active_version == 1
    job.refresh_from_db()
    assert job.status == "RUNNING"  # the caller decides: FAILED


def test_rollback_during_payment_insert(tmp_path):
    """No injection: the CHECK (installment_number >= 1) fails after DELETE + loan INSERT."""
    publish_rows(tmp_path, 1, *V1)
    before = slot_contents()
    bad = plan("NEW1", [1, 2]) + plan("NEW1", [0])
    with pytest.raises(IntegrityError):
        publish_rows(tmp_path, 2, [loan("NEW1")], bad)
    assert slot_contents() == before


def test_rollback_when_job_is_not_running(tmp_path):
    publish_rows(tmp_path, 1, *V1)
    before, job = slot_contents(), running_job("BANK001", "RETAIL")
    transition(job, SyncStatus.RUNNING, SyncStatus.FAILED, error_code="ABANDONED")
    with pytest.raises(IllegalTransition):
        publish_rows(tmp_path, 2, *V2, job=job)
    assert slot_contents() == before and slot_state().active_version == 1


def test_copy_failure_rolls_back(tmp_path):
    publish_rows(tmp_path, 1, *V1)
    before, job = slot_contents(), running_job("BANK001", "RETAIL")
    not_a_number = [loan("NEW1", original_loan_amount="abc")]
    # DatabaseError from django.db: the caller needs to know only one exception family.
    with pytest.raises(DatabaseError):
        publish_rows(tmp_path, 2, not_a_number, plan("NEW1"), job=job)
    assert slot_contents() == before
    # The connection is usable again and no staging table is left behind.
    publish_rows(tmp_path, 2, *V2, job=job)
    assert _loan_ids() == {"NEW1"}


def test_copy_refuses_other_column_order(tmp_path):
    credit = write_csv(tmp_path / "c.csv", "RETAIL", "credit", [loan("NEW1")])
    payment = write_csv(tmp_path / "p.csv", "RETAIL", "payment", plan("NEW1"))
    text = credit.read_text()
    swapped = text.replace("kkdf_amount,bsmv_rate", "bsmv_rate,kkdf_amount", 1)
    assert swapped != text
    credit.write_text(swapped)
    with pytest.raises(DatabaseError):
        job = running_job("BANK001", "RETAIL")
        publish(job, "BANK001", "RETAIL", 1, credit, payment, [CLEAN, CLEAN])
    assert _loan_ids() == set()


# ---- rejection -----------------------------------------------------------------------------
def test_reject_keeps_old_snapshot(tmp_path):
    publish_rows(tmp_path, 1, *V1)
    before, job = slot_contents(), running_job("BANK001", "RETAIL")

    with pytest.raises(RejectSnapshot) as rejected:
        publish_rows(tmp_path, 2, *ORPHAN, job=job)
    assert slot_contents() == before
    assert not ValidationSummary.unscoped.filter(job=job).exists()  # rolled back with the rest

    record_rejection(job, "BANK001", "RETAIL", 2, rejected.value.report)
    row = ValidationSummary.unscoped.get(job=job, rule_id="X003")
    assert (row.severity, row.file, row.count) == ("ERROR", "payment", 1)
    assert row.samples == [{"row": 3, "field": "loan_account_number", "value": "GHOST"}]
    job.refresh_from_db()
    assert job.status == "REJECTED"
    state = slot_state()
    assert (state.active_version, state.last_processed_version) == (1, 2)
    assert state.last_result == "REJECTED"
    assert slot_contents() == before


def test_profile_unchanged_after_rejected_sync(tmp_path):
    publish_rows(tmp_path, 1, *V1)
    before, job = slot_contents()["dw_field_profile"], running_job("BANK001", "RETAIL")
    assert before
    with pytest.raises(RejectSnapshot) as rejected:
        publish_rows(tmp_path, 2, *ORPHAN, job=job)
    record_rejection(job, "BANK001", "RETAIL", 2, rejected.value.report)
    assert slot_contents()["dw_field_profile"] == before


def test_rejection_refuses_job_of_another_slot(tmp_path):
    """BANK001's samples must never be stored under BANK002, nor under another loan type."""
    job = running_job("BANK001", "RETAIL")
    secret = [Finding("X003", "ERROR", "payment", 1, [{"row": 1, "field": "f", "value": "L1"}])]
    for tenant, loan_type in [("BANK002", "RETAIL"), ("BANK001", "COMMERCIAL")]:
        # Even a job object changed in memory does not help: the database row decides.
        job.tenant_id, job.loan_type = tenant, loan_type
        with pytest.raises(ValueError, match="does not belong"):
            record_rejection(job, tenant, loan_type, 5, secret)
        with pytest.raises(ValueError, match="does not belong"):
            publish_rows(tmp_path, 5, *V1, tenant=tenant, loan_type=loan_type, job=job)
        state = slot_state(tenant, loan_type)
        assert (state.last_processed_version, state.last_result) == (None, None)
    assert not ValidationSummary.unscoped.exists() and not FactLoan.unscoped.exists()
    job.refresh_from_db()
    assert job.status == "RUNNING"


def test_rejection_gives_up_on_a_locked_state_row(monkeypatch):
    assert warehouse.LOCK_TIMEOUT == "5s"  # plan §4.4 step D1
    monkeypatch.setattr(warehouse, "LOCK_TIMEOUT", "200ms")
    job = running_job("BANK001", "RETAIL")
    with _second_connection() as other:
        other.execute("SELECT 1 FROM ctl_dataset_state WHERE tenant_id = 'BANK001' FOR UPDATE")
        # If record_rejection() forgot its lock_timeout, this limit ends the wait instead.
        with connection.cursor() as cur:
            cur.execute("SET statement_timeout = '3s'")
        with pytest.raises(OperationalError, match="lock timeout"):
            record_rejection(job, "BANK001", "RETAIL", 1, [])
    job.refresh_from_db()
    assert job.status == "RUNNING"  # nothing half-written; the caller can try again


def test_rejection_and_success_reset_the_backoff(tmp_path):
    slot = DatasetState.unscoped.filter(tenant_id="BANK001", loan_type="RETAIL")
    slot.update(failure_count=4, next_retry_at=timezone.now())
    record_rejection(running_job("BANK001", "RETAIL"), "BANK001", "RETAIL", 1, [])
    assert (slot_state().failure_count, slot_state().next_retry_at) == (0, None)
    slot.update(failure_count=4, next_retry_at=timezone.now())
    publish_rows(tmp_path, 2, *V1)
    assert (slot_state().failure_count, slot_state().next_retry_at) == (0, None)


def test_late_rejection_does_not_hide_newer_result(tmp_path):
    publish_rows(tmp_path, 8, *V1)
    record_rejection(running_job("BANK001", "RETAIL"), "BANK001", "RETAIL", 7, [])
    state = slot_state()
    assert (state.last_processed_version, state.last_result) == (8, "SUCCEEDED")


# ---- version order and concurrency ----------------------------------------------------------
def test_older_job_cannot_overwrite_newer_version(tmp_path):
    publish_rows(tmp_path, 8, *V1)
    before, job = slot_contents(), running_job("BANK001", "RETAIL")
    with pytest.raises(StaleSnapshot) as stale:
        publish_rows(tmp_path, 7, *V2, job=job)
    assert stale.value.active_version == 8
    assert slot_contents() == before and slot_state().active_version == 8


def test_same_version_is_idempotent(tmp_path):
    publish_rows(tmp_path, 1, *V1)
    before, job = slot_contents(), running_job("BANK001", "RETAIL")
    with pytest.raises(StaleSnapshot):
        publish_rows(tmp_path, 1, *V1, job=job)
    transition(job, SyncStatus.RUNNING, SyncStatus.UNCHANGED)  # what the caller does
    assert slot_contents() == before
    job.refresh_from_db()
    assert job.status == "UNCHANGED"


def test_late_older_publish_keeps_rejected_version_processed(tmp_path):
    rejected = running_job("BANK001", "RETAIL")
    record_rejection(rejected, "BANK001", "RETAIL", 8, [])
    publish_rows(tmp_path, 7, *V1)
    state = slot_state()
    assert state.active_version == 7
    # last_result belongs to last_processed_version, not to active_version
    assert (state.last_processed_version, state.last_result) == (8, "REJECTED")

    publish_rows(tmp_path, 8, *V2)  # manual retry of the rejected version, now accepted
    state = slot_state()
    assert (state.active_version, state.last_processed_version) == (8, 8)
    assert state.last_result == "SUCCEEDED"


def test_readers_see_old_until_commit(tmp_path, monkeypatch):
    """A second connection reads twice while publish() is open: old data, complete, not blocked."""
    publish_rows(tmp_path, 1, *V1)
    reader = _second_connection(autocommit=True)
    reader.execute("SET lock_timeout = '1s'")  # a blocked reader fails instead of waiting
    seen = []

    def read():
        loans = "SELECT loan_account_number FROM dw_fact_loan ORDER BY 1"
        count = "SELECT count(*) FROM dw_fact_installment"
        version = "SELECT active_version FROM ctl_dataset_state WHERE active_version IS NOT NULL"
        ids = [r[0] for r in reader.execute(loans)]
        return ids, reader.execute(count).fetchone()[0], reader.execute(version).fetchone()[0]

    def read_before_last_step(*args, **kwargs):
        seen.append(read())  # everything is written, only the job update and COMMIT are left
        transition(*args, **kwargs)

    monkeypatch.setattr(warehouse, "_after_delete_hook", lambda: seen.append(read()))
    monkeypatch.setattr(warehouse, "transition", read_before_last_step)
    with reader:
        publish_rows(tmp_path, 2, *V2)
        seen.append(read())

    old, new = (["OLD1", "OLD2"], 4, 1), (["NEW1"], 2, 2)
    assert seen == [old, old, new]


def test_state_row_is_locked_before_delete(tmp_path, monkeypatch):
    """K17: while one publish replaces the slot, nobody else can take the slot's state row."""
    probe = (
        "SELECT 1 FROM ctl_dataset_state WHERE tenant_id = %s AND loan_type = 'RETAIL' "
        "FOR UPDATE NOWAIT"
    )
    checked = []

    def try_to_lock():
        with _second_connection() as other:
            assert other.execute(probe, ["BANK002"]).fetchone()  # other tenants are free
            with pytest.raises(psycopg.errors.LockNotAvailable):
                other.execute(probe, ["BANK001"])
            other.rollback()
        checked.append(True)

    monkeypatch.setattr(warehouse, "_after_delete_hook", try_to_lock)
    publish_rows(tmp_path, 1, *V1)
    assert checked == [True]


@pytest.mark.slow  # waits for the real 5 s lock_timeout
def test_lock_timeout_keeps_old_snapshot(tmp_path):
    """Another transaction holds the slot's state row: publish gives up after 5 s."""
    publish_rows(tmp_path, 1, *V1)
    before = slot_contents()
    with _second_connection() as other:
        other.execute("SELECT 1 FROM ctl_dataset_state WHERE tenant_id = 'BANK001' FOR UPDATE")
        with pytest.raises(OperationalError, match="lock timeout"):
            publish_rows(tmp_path, 2, *V2)
    assert slot_contents() == before


# ---- guards and helpers -----------------------------------------------------------------------
def test_publish_refuses_job_of_another_slot(tmp_path):
    job = running_job("BANK002", "RETAIL")
    with pytest.raises(ValueError, match="does not belong"):
        publish_rows(tmp_path, 1, *V1, job=job)
    assert _loan_ids() == set()


def test_publish_refuses_outer_transaction(tmp_path):
    with pytest.raises(RuntimeError, match="durable"), transaction.atomic():
        publish_rows(tmp_path, 1, *V1)


def test_statistics_failure_is_only_logged(tmp_path, monkeypatch, caplog):
    with connection.cursor() as cur:
        cur.execute("ALTER FUNCTION dw_analyze_facts() RENAME TO dw_analyze_facts_off")
    try:
        with caplog.at_level(logging.WARNING, logger="adapter.warehouse"):
            publish_rows(tmp_path, 1, *V1)
    finally:
        with connection.cursor() as cur:
            cur.execute("ALTER FUNCTION dw_analyze_facts_off() RENAME TO dw_analyze_facts")
    assert "dw_analyze_facts() failed" in caplog.text
    assert _loan_ids() == {"OLD1", "OLD2"} and slot_state().last_result == "SUCCEEDED"


@pytest.mark.skipif(resolve_binary() is None, reason="loan-normalizer binary not built")
@pytest.mark.parametrize("loan_type", ["RETAIL", "COMMERCIAL"])
def test_end_to_end_through_rust_binary(tmp_path, loan_type):
    """Raw bank CSV -> loan-normalizer -> publish: both sides agree on columns and format."""
    snapshot = build_snapshot(loan_type, 5)
    outputs, reports = normalize(tmp_path, loan_type, snapshot.credit, snapshot.payment)
    job = running_job("BANK001", loan_type)
    result = publish(job, "BANK001", loan_type, 1, *outputs, reports)

    assert result.row_counts == {"credit": 5, "payment": 10}
    assert _loan_ids("BANK001", loan_type) == set(snapshot.loan_ids)
    # format fixes are reported as counts (NO-01), and nothing else was found
    assert {f.severity for f in result.report} == {"FIX"}
    saved = ValidationSummary.unscoped.filter(job=job)
    assert {(s.rule_id, s.file, s.count) for s in saved} == {
        (f.rule_id, f.file, f.count) for f in result.report
    }
    assert SyncJob.unscoped.get(pk=job.pk).status == "SUCCEEDED"
