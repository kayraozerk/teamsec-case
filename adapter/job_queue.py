"""The job queue on top of ctl_sync_job: ask, claim, fail, retry (plan §4.3, cards K05, K17-K19).

The rules, in one place:
* A slot = (tenant_id, loan_type) has at most one QUEUED/RUNNING job (index `one_active_job`).
* If the NEWEST job of a slot is FAILED, that failure is "open": the next attempt, automatic or
  manual, uses the same row again, so a bank outage of hours is one row and not hundreds.
  `attempts` counts them; all times and results in the row are those of the latest attempt.
* Jobs run in the order in which they were queued.
* Status changes go through jobs.transition() only.
"""

from __future__ import annotations

import logging
from contextlib import contextmanager, suppress
from datetime import datetime, timedelta

from django.core.exceptions import ObjectDoesNotExist
from django.db import DatabaseError, IntegrityError, connection, transaction
from django.db.models import F
from django.utils import timezone

from adapter.failures import MESSAGES, describe
from adapter.jobs import IllegalTransition, transition
from adapter.models import DatasetState, SyncJob, SyncStage, SyncStatus
from adapter.warehouse import LOCK_TIMEOUT

logger = logging.getLogger(__name__)

MANUAL, SCHEDULED = "MANUAL", "SCHEDULED"
ACTIVE = (SyncStatus.QUEUED, SyncStatus.RUNNING)
FIRST_RETRY_S = 30
LONGEST_RETRY_S = 600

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
    # NEDEN: migration 0003 creates this row for the first tenants, nobody does for a new one.
    DatasetState.unscoped.get_or_create(tenant_id=tenant_id, loan_type=loan_type)
    # NEDEN more than one look: between our look and our requeue() the scan can record another
    # failed attempt on the same row. Without a second look the person's wish would be lost.
    for _ in range(3):
        newest = newest_job(tenant_id, loan_type)
        # NEDEN next_retry_at is not looked at: a person asking now skips the backoff (K18).
        # NEDEN MANUAL: the row may come from the schedule, and only a manual job may process a
        # rejected version again (sync.is_new).
        if not newest or newest.status != SyncStatus.FAILED or requeue(newest, MANUAL):
            break
    if newest and newest.status == SyncStatus.QUEUED:
        # Same reason: the person's wish must not be lost in a scheduled job. If the worker has
        # just claimed it, it runs as it is.
        with suppress(IllegalTransition):
            transition(newest, SyncStatus.QUEUED, SyncStatus.QUEUED, trigger=MANUAL)
    elif newest is None or newest.status not in (*ACTIVE, SyncStatus.FAILED):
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
    # NEDEN created_at: it is the place in the queue. With its old value a job that fails again
    # and again would always be ahead of everybody who asked later.
    fresh = FRESH_ATTEMPT | {"trigger": trigger, "created_at": timezone.now()}
    try:
        with transaction.atomic():
            transition(job, SyncStatus.FAILED, SyncStatus.QUEUED, **fresh)
        return True
    except (IllegalTransition, IntegrityError):
        return False


# ---- doing the work ----------------------------------------------------------------------
def claim_next_job(queued_until: datetime | None = None) -> SyncJob | None:
    """Move the longest waiting QUEUED job to RUNNING and return it.

    NEDEN first in, first out is also fair: a tenant can have one job per loan type in the queue,
    and when it asks again after that, it stands behind everybody who is already waiting.
    """
    with transaction.atomic():
        # NEDEN SKIP LOCKED: a second worker does not wait for the row the first one is just
        # claiming; it takes the next job. The lock lasts only until this small COMMIT; from
        # then on status = RUNNING keeps others away.
        queued = SyncJob.unscoped.select_for_update(skip_locked=True)
        queued = queued.filter(status=SyncStatus.QUEUED)
        if queued_until is not None:
            queued = queued.filter(created_at__lte=queued_until)
        job = queued.order_by("created_at").first()
        if job is not None:
            _start(job)
    return job


def _start(job: SyncJob) -> None:
    transition(
        job,
        SyncStatus.QUEUED,
        SyncStatus.RUNNING,
        stage=SyncStage.FETCHING,
        started_at=timezone.now(),
        attempts=F("attempts") + 1,
    )
    job.refresh_from_db()  # `attempts` is what later transitions compare with


def record_failed_scan(tenant_id: str, loan_type: str, code: str) -> None:
    """The bank did not answer the scan: show that as a failed attempt of this slot.

    NEDEN no normal job: it would put the same question to the same silent bank once more.
    NEDEN one transaction: no other worker can claim the job while it is QUEUED for a moment.
    """
    with transaction.atomic():
        job = newest_job(tenant_id, loan_type)
        if job and job.status == SyncStatus.FAILED:
            if not requeue(job, job.trigger):
                return
            job.refresh_from_db()
        else:
            job = open_job(tenant_id, loan_type, SCHEDULED)
            if job is None:  # a manual sync arrived meanwhile and will report by itself
                return
        _start(job)
        fail_job(job, code)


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
    """RUNNING -> FAILED, then plan the next automatic attempt.

    NEDEN the same backoff for every code, also BANK_AUTH: a wrong key is not repeated within a
    job, but one question every 10 minutes costs nothing, and once the key is corrected at the
    bank the sync heals by itself.
    """
    try:
        transition(
            job,
            SyncStatus.RUNNING,
            SyncStatus.FAILED,
            error_code=code,
            error_message=MESSAGES[code],
        )
    except IllegalTransition:
        logger.warning("job %s is no longer ours to close, %s not recorded", job.pk, code)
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
    except (DatabaseError, ObjectDoesNotExist) as exc:
        logger.warning("job %s: backoff not saved (%s)", job.pk, describe(exc))


def retry_delay(failure_count: int) -> timedelta:
    """30 s, 1, 2, 4, 8 min, then always 10 min."""
    return timedelta(seconds=min(FIRST_RETRY_S * 2 ** (failure_count - 1), LONGEST_RETRY_S))


def reap_abandoned() -> None:
    """Close jobs that a dead worker left RUNNING; their data was rolled back by PostgreSQL.

    NEDEN no heartbeat: call this only while holding WorkerLock and without a job of your own.
    Then nobody can be working on a RUNNING job. Second guard: should a worker have lost the lock
    without noticing, its publish() fails in transition() and rolls back.
    """
    for job in SyncJob.unscoped.filter(status=SyncStatus.RUNNING):
        fail_job(job, "ABANDONED")


def _slot(job: SyncJob):
    return DatasetState.objects.for_tenant(job.tenant_id).filter(loan_type=job.loan_type)
