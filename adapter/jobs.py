"""The single door for ctl_sync_job.status changes (plan §4.3, K19)."""

from __future__ import annotations

from django.utils import timezone

from adapter.models import SyncJob, SyncStatus

FINAL_STATUSES = {
    SyncStatus.SUCCEEDED,
    SyncStatus.REJECTED,
    SyncStatus.FAILED,
    SyncStatus.UNCHANGED,
}


class IllegalTransition(Exception):
    """The job was not in the expected status, so nothing was changed."""


def transition(job: SyncJob, from_: SyncStatus, to: SyncStatus, **fields) -> None:
    """UPDATE ... WHERE id = job AND status = from_; `fields` are extra columns to set.

    NEDEN a conditional UPDATE instead of `job.status = to; job.save()`: `job` in memory may be
    old (e.g. the reaper already closed it). The WHERE clause lets the database decide, so two
    processes can never both move the same job.

    NEDEN `job` itself is not changed: the caller's transaction can still roll back and memory
    would then disagree with the table. Call job.refresh_from_db() to see the new status.
    """
    if to in FINAL_STATUSES:
        # NEDEN stage = None: a stage only has a meaning while the job is RUNNING.
        fields = {"stage": None, "finished_at": timezone.now(), **fields}
    changed = SyncJob.unscoped.filter(pk=job.pk, status=from_).update(status=to, **fields)
    if changed != 1:
        raise IllegalTransition(f"job {job.pk}: not in status {from_}, cannot move to {to}")
