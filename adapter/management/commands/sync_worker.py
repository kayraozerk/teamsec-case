"""The worker process (plan §4.3, cards K05 and K18): find new snapshots and run the jobs.

The loop, once a second:
    if --interval seconds have passed: ask the bank about every slot, run a job between two slots
    then run the jobs that are queued, but stop as soon as the next look at the bank is due

NEDEN mixed like this: neither a silent bank nor a tenant that asks for a sync again and again
may keep the other tenants waiting.
"""

import logging
import signal
import time
from datetime import datetime

import psycopg
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError, connection
from django.utils import timezone

from adapter.bank_client import BankClient, BankError
from adapter.failures import describe
from adapter.job_queue import (
    ACTIVE,
    SCHEDULED,
    claim_next_job,
    newest_job,
    open_job,
    reap_abandoned,
    record_failed_scan,
    requeue,
)
from adapter.models import DatasetState, SyncStatus
from adapter.normalizer import MissingBinary, check_binary
from adapter.sync import fetch_manifest, is_new, run_job
from adapter.worker_lock import AnotherWorker, WorkerLock
from adapter.workspace import remove_leftovers

logger = logging.getLogger(__name__)

# NEDEN shorter than --interval: looking into our own table is cheap, and a manual sync should
# not wait for the next look at the bank.
QUEUE_POLL_S = 1


class Command(BaseCommand):
    help = "Poll the bank for new snapshots and process queued sync jobs."

    def add_arguments(self, parser):
        parser.add_argument("--interval", type=int, default=settings.POLL_INTERVAL)
        parser.add_argument("--once", action="store_true", help="one round, then exit")

    def handle(self, *args, interval: int, once: bool, **options):
        try:
            check_binary()  # NEDEN at startup: better no worker than one that fails every job
        except MissingBinary as exc:
            raise CommandError(str(exc)) from exc
        self.stopping = False
        self.must_clean_up = False
        self.lock = WorkerLock()
        bank = BankClient(settings.BANK_BASE_URL, settings.BANK_KEYS)
        try:
            try:
                self.take_over()
            except (DatabaseError, psycopg.Error) as exc:
                raise CommandError(f"cannot use the database: {describe(exc)}") from exc
            if once:
                self.scan_all(bank)
                self.drain(bank)
            else:
                self.run_forever(bank, interval)
        finally:
            bank.close()
            self.lock.release()

    def run_forever(self, bank: BankClient, interval: int) -> None:
        # NEDEN only a flag: the running job is finished first, then the loop ends. If Docker
        # loses patience and kills us, PostgreSQL rolls back and the next start reaps the job.
        for signum in (signal.SIGTERM, signal.SIGINT):
            signal.signal(signum, self._request_stop)
        logger.info("worker started, looking at the bank every %s s", interval)
        next_scan = 0.0
        while not self.stopping:
            try:
                if time.monotonic() >= next_scan:
                    next_scan = time.monotonic() + interval
                    self.scan_all(bank)
                self.drain(bank, until=next_scan)
            except AnotherWorker:
                raise
            except Exception as exc:
                # E.g. the database is down. The job we were running may still say RUNNING,
                # because we could not write its failure: take_over() has to close it.
                logger.error("round failed, next try in %s s: %s", interval, describe(exc))
                self._forget_broken_connection()
                self.must_clean_up = True
                self._pause(interval)
            self._pause(QUEUE_POLL_S)
        logger.info("worker stopped")

    def take_over(self) -> None:
        """Make sure we are the only worker, and tidy up after the one before us.

        Called before every piece of work: if the lock's connection broke, the lock is taken
        again, or, if another worker was faster, this process ends (AnotherWorker).
        """
        if self.lock.ensure():
            self.must_clean_up = True
        if self.must_clean_up:
            reap_abandoned()
            remove_leftovers()
            self.must_clean_up = False

    def scan_all(self, bank: BankClient) -> None:
        # NEDEN from the table: the slots are data (migration 0003), not a list in the code.
        slots = DatasetState.unscoped.order_by("tenant_id", "loan_type")
        for tenant_id, loan_type in list(slots.values_list("tenant_id", "loan_type")):
            if self.stopping:
                return
            self.take_over()
            try:
                scan_slot(bank, tenant_id, loan_type)
            except Exception as exc:  # NEDEN: one broken slot must not hide the other five
                logger.error("scan of %s/%s failed: %s", tenant_id, loan_type, describe(exc))
                self._forget_broken_connection()
            self.run_next_job(bank)

    def drain(self, bank: BankClient, until: float = float("inf")) -> None:
        """Run the jobs that are queued now; leave early when the next scan is due."""
        # NEDEN "queued now": jobs that arrive meanwhile wait for the next call. Otherwise a
        # tenant that keeps asking would keep us here, and `--once` would never end.
        now = timezone.now()
        while self.run_next_job(bank, queued_until=now) and time.monotonic() < until:
            pass

    def run_next_job(self, bank: BankClient, queued_until: datetime | None = None) -> bool:
        if self.stopping:
            return False
        self.take_over()
        job = claim_next_job(queued_until)
        if job is None:
            return False
        run_job(job, bank)
        return True

    def _forget_broken_connection(self) -> None:
        connection.close_if_unusable_or_obsolete()  # Django then opens a new one when needed

    def _request_stop(self, signum, frame) -> None:
        self.stopping = True

    def _pause(self, seconds: float) -> None:
        """Sleep in short steps, so that a stop request is seen within a second."""
        end = time.monotonic() + seconds
        while not self.stopping and (left := end - time.monotonic()) > 0:
            time.sleep(min(left, 1))


def scan_slot(bank: BankClient, tenant_id: str, loan_type: str) -> None:
    """Ask the bank once about this slot and queue a job if there is something to do."""
    newest = newest_job(tenant_id, loan_type)
    if newest and newest.status in ACTIVE:
        return
    failed = newest is not None and newest.status == SyncStatus.FAILED
    if failed and not _retry_is_due(tenant_id, loan_type):
        return
    try:
        # NEDEN no retry: we ask again in the next scan anyway, and five other slots are waiting.
        manifest = fetch_manifest(bank, tenant_id, loan_type, retry=False)
    except BankError as exc:
        logger.warning("no manifest for %s/%s: %s", tenant_id, loan_type, exc.code)
        record_failed_scan(tenant_id, loan_type, exc.code)
        return
    if failed:
        requeue(newest, newest.trigger)
    elif manifest and is_new(manifest.version, tenant_id, loan_type, SCHEDULED):
        open_job(tenant_id, loan_type, SCHEDULED)


def _retry_is_due(tenant_id: str, loan_type: str) -> bool:
    state = DatasetState.objects.for_tenant(tenant_id).get(loan_type=loan_type)
    return state.next_retry_at is None or state.next_retry_at <= timezone.now()
