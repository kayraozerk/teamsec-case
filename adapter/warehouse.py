"""Atomic snapshot publish (plan §4.4 step D, cards K15-K20).

One call replaces everything the warehouse holds for one slot = (tenant_id, loan_type).
It all happens in ONE transaction: a reader sees the complete old snapshot until COMMIT and
the complete new one after it; any exception before COMMIT leaves the old snapshot untouched.

What the caller (adapter/sync.py) does with the outcome:
    returns PublishResult    -> nothing left to do, the job is already SUCCEEDED
    raises RejectSnapshot    -> record_rejection(...)          job becomes REJECTED (bad data)
    raises StaleSnapshot     -> transition(... UNCHANGED)      a newer version is already live
    raises anything else     -> transition(... FAILED)         infrastructure, retried later
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path

from django.db import DatabaseError, connection, transaction
from django.db.models import Q
from django.utils import timezone
from psycopg import sql

from adapter.checks import run_checks
from adapter.contract import Contract, load_contract
from adapter.findings import (
    Finding,
    has_errors,
    limit_samples,
    rust_findings,
    storable_samples,
)
from adapter.jobs import transition
from adapter.models import DatasetState, SyncJob, SyncStatus, ValidationSummary
from adapter.profiling import compute_profiles, replace_profiles
from adapter.staging import column_list, load_staging, staging_columns

logger = logging.getLogger(__name__)

STG_LOAN = sql.Identifier("stg_loan")
STG_INSTALLMENT = sql.Identifier("stg_installment")
LOCK_TIMEOUT = "5s"  # longest wait for a lock held by somebody else
STATEMENT_TIMEOUT = "15min"  # longest single SQL statement


@dataclass(frozen=True)
class PublishResult:
    version: int
    row_counts: dict[str, int]  # {"credit": n, "payment": n}
    report: list[Finding]


class RejectSnapshot(Exception):
    """The snapshot has at least one ERROR. `report` survives the rollback in memory (K16)."""

    def __init__(self, report: list[Finding]):
        super().__init__("snapshot rejected")
        self.report = report


class StaleSnapshot(Exception):
    """`version` is not newer than the live version (K17)."""

    def __init__(self, version: int, active_version: int, report: list[Finding]):
        super().__init__(f"version {version} is not newer than active version {active_version}")
        self.active_version = active_version
        self.report = report


def publish(
    job: SyncJob,
    tenant_id: str,
    loan_type: str,
    version: int,
    credit_csv: Path,
    payment_csv: Path,
    rust_reports: list[dict],  # [credit report, payment report]
    *,
    content_sha256: dict | None = None,  # {"credit": ..., "payment": ...} from the manifest
    contract: Contract | None = None,
) -> PublishResult:
    """Replace the slot with this snapshot, or raise and change nothing (steps D1-D17)."""
    _check_job_slot(job, tenant_id, loan_type)
    contract = contract or load_contract()
    loan_columns = staging_columns(contract, loan_type, "credit")
    installment_columns = staging_columns(contract, loan_type, "payment")
    slot = [tenant_id, loan_type]

    # NEDEN durable=True: Django refuses to run this inside another atomic() block, so leaving
    # the `with` is always a real COMMIT, never only a savepoint of somebody else's transaction.
    with transaction.atomic(durable=True), connection.cursor() as cur:
        # D1. NEDEN SET LOCAL: valid for this transaction only. No statement can hang forever.
        cur.execute(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'")
        cur.execute(f"SET LOCAL statement_timeout = '{STATEMENT_TIMEOUT}'")
        # D2. Reserved for row level security (P1): set_config('app.tenant_id', ...).

        # D3 + D4. Load both files into staging; the warehouse is not touched yet.
        row_counts = {
            "credit": load_staging(cur, STG_LOAN, loan_columns, credit_csv),
            "payment": load_staging(cur, STG_INSTALLMENT, installment_columns, payment_csv),
        }

        # D5. Duplicates, orphans and loan <-> plan checks, merged with what Rust reported.
        findings = rust_findings(rust_reports) + run_checks(cur, contract)
        report = limit_samples(findings, contract)

        # D6. NEDEN raise instead of return: the exception leaves the `with` block, and that is
        # what makes Django roll back. The report travels in memory; written here, it would be
        # rolled back too (K16).
        if has_errors(report):
            raise RejectSnapshot(report)

        # D7. NEDEN before the lock: this reads staging only, so the lock below is held shorter.
        profiles = compute_profiles(cur, contract, loan_type, STG_LOAN, STG_INSTALLMENT)

        # D8. NEDEN FOR UPDATE: a second publish of the same slot waits here until we finish.
        # A row lock ends with the transaction, so it cannot leak like an advisory lock (K17).
        state = DatasetState.objects.for_tenant(tenant_id).select_for_update()
        state = state.get(loan_type=loan_type)

        # D9. NEDEN after the lock: the lock stops two writers at once but not a wrong ORDER.
        # Only under the lock can active_version no longer change between check and replace.
        if state.active_version is not None and version <= state.active_version:
            raise StaleSnapshot(version, state.active_version, report)

        # D10 + D11. NEDEN DELETE, not TRUNCATE: TRUNCATE empties the table for every tenant and
        # blocks all readers. NEDEN installments first: their foreign key points at the loans.
        cur.execute("DELETE FROM dw_fact_installment WHERE tenant_id = %s AND loan_type = %s", slot)
        cur.execute("DELETE FROM dw_fact_loan WHERE tenant_id = %s AND loan_type = %s", slot)
        _after_delete_hook()

        # D12 + D13. Loans first this time, for the same foreign key.
        cur.execute(
            sql.SQL(
                "INSERT INTO dw_fact_loan "
                "(tenant_id, loan_type, batch_job_id, source_version, {columns}) "
                "SELECT %s, %s, %s, %s, {columns} FROM stg_loan"
            ).format(columns=column_list(loan_columns)),
            [*slot, job.pk, version],
        )
        cur.execute(
            sql.SQL(
                "INSERT INTO dw_fact_installment (tenant_id, loan_type, {columns}) "
                "SELECT %s, %s, {columns} FROM stg_installment"
            ).format(columns=column_list(installment_columns)),
            slot,
        )

        # D14. NEDEN same transaction: data and profile always describe the same version (K20).
        replace_profiles(cur, tenant_id, loan_type, version, profiles)

        # D15. Warnings of an accepted snapshot.
        _save_report(job, tenant_id, loan_type, report)

        # D16. The slot now points at this version; the failure backoff starts from zero again.
        state.active_version = version
        state.active_job = job
        # NEDEN the if: last_processed_version and last_result are a PAIR, "the newest version we
        # finished and how it ended". If v8 was rejected and a late v7 goes live now, the pair
        # stays (8, REJECTED), so v8 is not downloaded again (K18); active_version says 7 is live.
        if version >= (state.last_processed_version or 0):
            state.last_processed_version = version
            state.last_result = SyncStatus.SUCCEEDED
        state.content_sha256 = content_sha256
        state.published_at = timezone.now()
        state.row_counts = row_counts
        state.failure_count = 0
        state.next_retry_at = None
        state.save()  # safe read-modify-write: the row has been locked since D8

        # D17. NEDEN inside: if the job is no longer RUNNING this raises and the data rolls back,
        # so "SUCCEEDED" and "new data is live" are always true together.
        transition(job, SyncStatus.RUNNING, SyncStatus.SUCCEEDED, counts=row_counts)
    # COMMIT happened here.

    _refresh_statistics()
    return PublishResult(version, row_counts, report)


def record_rejection(
    job: SyncJob, tenant_id: str, loan_type: str, version: int, report: list[Finding]
) -> None:
    """Store why a snapshot was refused. Call it AFTER publish() rolled back (K16).

    Also used when Rust exits with 2: report = rust_findings([credit, payment]).
    """
    _check_job_slot(job, tenant_id, loan_type)
    report = limit_samples(report, load_contract())
    with transaction.atomic(durable=True), connection.cursor() as cur:
        cur.execute(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'")  # as in publish()
        _save_report(job, tenant_id, loan_type, report)
        # NEDEN last_processed_version moves but active_version does not: the old data stays
        # live and the worker does not download the same broken version every 30 s (K18).
        # NEDEN the filter: a late rejection of v7 must not overwrite the result of v8.
        # NEDEN the backoff is reset as in publish(): it counts infrastructure failures in a row,
        # and this round reached the bank, Rust and the database; only the data was bad (K19).
        not_newer = Q(last_processed_version=None) | Q(last_processed_version__lte=version)
        slot = DatasetState.objects.for_tenant(tenant_id).filter(loan_type=loan_type)
        slot.filter(not_newer).update(
            last_processed_version=version,
            last_result=SyncStatus.REJECTED,
            failure_count=0,
            next_retry_at=None,
        )
        transition(job, SyncStatus.RUNNING, SyncStatus.REJECTED)


def _check_job_slot(job: SyncJob, tenant_id: str, loan_type: str) -> None:
    """Refuse a job that belongs to another slot, before anything is written.

    NEDEN: a caller that mixes up two jobs would store one bank's data under another bank.
    NEDEN a query: the table is the truth; the `job` object in memory may have been changed.
    """
    jobs = SyncJob.objects.for_tenant(tenant_id).filter(pk=job.pk, loan_type=loan_type)
    if not jobs.exists():
        raise ValueError(f"job {job.pk} does not belong to {tenant_id}/{loan_type}")


def _save_report(job: SyncJob, tenant_id: str, loan_type: str, report: list[Finding]) -> None:
    ValidationSummary.unscoped.bulk_create(
        ValidationSummary(
            job=job,
            tenant_id=tenant_id,
            loan_type=loan_type,
            rule_id=finding.rule_id,
            severity=finding.severity,
            file=finding.file,
            count=finding.count,
            samples=storable_samples(finding.samples),
        )
        for finding in report
    )


def _after_delete_hook() -> None:
    """Does nothing in production.

    NEDEN it exists: the most dangerous moment is "old rows deleted, new rows not inserted".
    Tests replace this function with one that raises (or that reads from a second connection)
    exactly there, to prove that the old snapshot survives.
    """


def _refresh_statistics() -> None:
    """Step E: update the planner statistics of the fact tables after the big replace."""
    # NEDEN after COMMIT and only logged: the data is already live and correct; old statistics
    # make queries slower, not wrong, so they must not turn a good publish into a failure.
    try:
        with connection.cursor() as cur:
            cur.execute("SELECT dw_analyze_facts()")
    except DatabaseError:
        logger.warning("dw_analyze_facts() failed after publish", exc_info=True)
