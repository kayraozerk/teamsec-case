"""The job queue on top of ctl_sync_job: ask, claim, fail, retry (plan §4.3, cards K05, K17-K19).

The rules, in one place:
* A slot = (tenant_id, loan_type) has at most one QUEUED/RUNNING job (index `one_active_job`).
* If the NEWEST job of a slot is FAILED, that failure is "open": the next attempt, automatic or
  manual, uses the same row again, so a bank outage of hours is one row and not hundreds.
* Status changes go through jobs.transition() only.
"""

from __future__ import annotations

import logging
from contextlib import contextmanager
from datetime import timedelta

from django.db import DatabaseError, IntegrityError, connection, transaction
from django.db.models import F
from django.utils import timezone

from adapter.jobs import IllegalTransition, transition
from adapter.models import DatasetState, SyncJob, SyncStage, SyncStatus
from adapter.warehouse import LOCK_TIMEOUT

logger = logging.getLogger(__name__)

MANUAL, SCHEDULED = "MANUAL", "SCHEDULED"
ACTIVE = (SyncStatus.QUEUED, SyncStatus.RUNNING)
FIRST_RETRY_S = 30
LONGEST_RETRY_S = 600

# NEDEN fixed texts: str(exception) can quote cell values (Rust's stderr, PostgreSQL's DETAIL).
# These columns are shown by the API, so only text that was written here is ever stored. The
# full exception goes to the worker log, next to the job id.
MESSAGES = {
    "BANK_UNAVAILABLE": "The bank could not be reached or gave no usable answer.",
    "BANK_AUTH": "The bank refused the adapter's credential.",
    "TRUNCATED_PAYLOAD": "A downloaded file does not match the bank's manifest.",
    "VERSION_GONE": "The bank no longer offers this snapshot version.",
    "PROCESSOR_ERROR": "loan-normalizer stopped with an error.",
    "PROCESSOR_TIMEOUT": "loan-normalizer did not finish in time.",
    "STORAGE_ERROR": "Writing to the disk or the database failed.",
    "LOCK_TIMEOUT": "Another transaction kept the dataset locked for too long.",
    "ABANDONED": "The worker stopped while it was processing this job.",
    "INTERNAL_ERROR": "Unexpected error; the worker log has the details.",
    # Reasons of an UNCHANGED job:
    "STALE": "A newer version went live while this job was running.",
    "NO_SNAPSHOT": "The bank has not published a snapshot yet.",
}

# What a new attempt on an old row must forget about the previous attempt.
FRESH_ATTEMPT = {
    "error_code": None,
    "error_message": None,
    "source_version": None,
    "started_at": None,
    "finished_at": None,
    "counts": {},
    "timings": {},
}


@contextmanager
def short_transaction():
    """A small write that gives up after 5 s instead of waiting behind somebody's publish."""
    with transaction.atomic(), connection.cursor() as cur:
        cur.execute(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'")
        yield


def newest_job(tenant_id: str, loan_type: str) -> SyncJob | None:
    jobs = SyncJob.objects.for_tenant(tenant_id).filter(loan_type=loan_type)
    return jobs.order_by("-created_at").first()


# ---- asking for work ---------------------------------------------------------------------
def request_sync(tenant_id: str, loan_type: str) -> tuple[SyncJob, bool]:
    """POST /api/sync: (the job to follow, True if that job row already existed)."""
    newest = newest_job(tenant_id, loan_type)
    if newest and newest.status == SyncStatus.FAILED:
        # NEDEN next_retry_at is not looked at: a person asking now skips the backoff (K18).
        # NEDEN MANUAL: the row may come from the schedule, and only a manual job may process a
        # rejected version again (sync.is_new).
        requeue(newest, MANUAL)
    elif newest is None or newest.status not in ACTIVE:
        job = open_job(tenant_id, loan_type, MANUAL)
        if job:
            return job, False
    # The slot already had a job, or somebody else queued one a moment before us.
    return newest_job(tenant_id, loan_type), True


def open_job(tenant_id: str, loan_type: str, trigger: str) -> SyncJob | None:
    """Insert a QUEUED job; None if the slot already has an active one."""
    try:
        # NEDEN insert and catch, not "SELECT, then INSERT": two requests can both see "no job".
        # The unique index decides. atomic() = a savepoint, so an outer transaction survives.
        with transaction.atomic():
            return SyncJob.unscoped.create(
                tenant_id=tenant_id, loan_type=loan_type, trigger=trigger
            )
    except IntegrityError:
        return None


def requeue(job: SyncJob, trigger: str) -> bool:
    """FAILED -> QUEUED on the same row; False if somebody else was faster."""
    try:
        with transaction.atomic():
            transition(job, SyncStatus.FAILED, SyncStatus.QUEUED, trigger=trigger, **FRESH_ATTEMPT)
        return True
    except (IllegalTransition, IntegrityError):
        return False


# ---- doing the work ----------------------------------------------------------------------
def claim_next_job() -> SyncJob | None:
    """Move the oldest QUEUED job to RUNNING and return it."""
    with transaction.atomic():
        # NEDEN SKIP LOCKED: a second worker does not wait for the row the first one is just
        # claiming; it takes the next job. The lock lasts only until this small COMMIT; from
        # then on status = RUNNING keeps others away.
        queued = SyncJob.unscoped.select_for_update(skip_locked=True)
        job = queued.filter(status=SyncStatus.QUEUED).order_by("created_at").first()
        if job is None:
            return None
        transition(
            job,
            SyncStatus.QUEUED,
            SyncStatus.RUNNING,
            stage=SyncStage.FETCHING,
            started_at=timezone.now(),
            attempts=F("attempts") + 1,
        )
    job.refresh_from_db()
    return job


def finish_unchanged(job: SyncJob, reason: str | None = None) -> None:
    """RUNNING -> UNCHANGED: there was nothing newer to load."""
    with short_transaction():
        transition(
            job,
            SyncStatus.RUNNING,
            SyncStatus.UNCHANGED,
            error_code=reason,
            error_message=MESSAGES.get(reason),
        )
        # The bank answered, so the row of failures is over (publish() does the same).
        _slot(job).update(failure_count=0, next_retry_at=None)


def fail_job(job: SyncJob, code: str) -> None:
    """RUNNING -> FAILED, then plan the next automatic attempt."""
    try:
        transition(
            job,
            SyncStatus.RUNNING,
            SyncStatus.FAILED,
            error_code=code,
            error_message=MESSAGES[code],
        )
    except IllegalTransition:
        logger.warning("job %s is already closed, %s not recorded", job.pk, code)
        return
    # NEDEN two transactions: the state row can be locked by someone else (that may be the very
    # reason of this failure). The job must leave RUNNING anyway. If only the second write is
    # lost, next_retry_at is old or empty, and the job is simply retried in the next scan.
    try:
        with short_transaction():
            state = _slot(job).select_for_update().get()
            state.failure_count += 1
            state.next_retry_at = timezone.now() + retry_delay(state.failure_count)
            state.save(update_fields=["failure_count", "next_retry_at"])
    except DatabaseError:
        logger.warning("job %s: backoff not saved, retry in the next scan", job.pk, exc_info=True)


def retry_delay(failure_count: int) -> timedelta:
    """30 s, 1, 2, 4, 8 min, then always 10 min."""
    return timedelta(seconds=min(FIRST_RETRY_S * 2 ** (failure_count - 1), LONGEST_RETRY_S))


def reap_abandoned() -> None:
    """Close jobs that a dead worker left RUNNING; their data was rolled back by PostgreSQL.

    NEDEN no heartbeat: there is ONE worker process, so when it starts nobody can be working on
    a RUNNING job. If a second worker did own it, its publish() would fail in transition() and
    roll back: work is lost, data is not.
    """
    for job in SyncJob.unscoped.filter(status=SyncStatus.RUNNING):
        fail_job(job, "ABANDONED")


def _slot(job: SyncJob):
    return DatasetState.objects.for_tenant(job.tenant_id).filter(loan_type=job.loan_type)
