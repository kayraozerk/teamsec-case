"""The worker process (plan §4.3, cards K05 and K18): find new snapshots and run the jobs.

One round = close jobs a dead worker left behind (only when needed), look at the bank's
manifests (every --interval seconds), then run everything in the queue.
"""

import logging
import signal
import time

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import connection
from django.utils import timezone

from adapter.bank_client import BankClient, BankError
from adapter.job_queue import (
    ACTIVE,
    SCHEDULED,
    claim_next_job,
    newest_job,
    open_job,
    reap_abandoned,
    requeue,
)
from adapter.models import DatasetState, SyncStatus
from adapter.normalizer import MissingBinary, check_binary
from adapter.sync import fetch_manifest, is_new, run_job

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
        self.reap_needed = True  # RUNNING jobs at startup belong to a worker that died
        bank = BankClient(settings.BANK_BASE_URL, settings.BANK_KEYS)
        try:
            if once:
                self.run_round(bank, scan=True)
            else:
                self.run_forever(bank, interval)
        finally:
            bank.close()

    def run_forever(self, bank: BankClient, interval: int) -> None:
        # NEDEN only a flag: the running job is finished first, then the loop ends. If Docker
        # loses patience and kills us, PostgreSQL rolls back and the next start reaps the job.
        for signum in (signal.SIGTERM, signal.SIGINT):
            signal.signal(signum, self._request_stop)
        logger.info("worker started, looking at the bank every %s s", interval)
        next_scan = 0.0
        while not self.stopping:
            scan = time.monotonic() >= next_scan
            if scan:
                next_scan = time.monotonic() + interval
            try:
                self.run_round(bank, scan)
            except Exception:
                # E.g. the database is down. NEDEN reap: the job we were running may still say
                # RUNNING because we could not write its failure.
                logger.exception("worker round failed, next try in %s s", interval)
                connection.close_if_unusable_or_obsolete()
                self.reap_needed = True
                self._pause(interval)
            self._pause(QUEUE_POLL_S)
        logger.info("worker stopped")

    def run_round(self, bank: BankClient, scan: bool) -> None:
        if self.reap_needed:
            reap_abandoned()
            self.reap_needed = False
        if scan:
            self.scan_all(bank)
        while not self.stopping and (job := claim_next_job()):
            run_job(job, bank)

    def scan_all(self, bank: BankClient) -> None:
        # NEDEN from the table: the slots are data (migration 0003), not a list in the code.
        slots = DatasetState.unscoped.order_by("tenant_id", "loan_type")
        for tenant_id, loan_type in list(slots.values_list("tenant_id", "loan_type")):
            if self.stopping:
                return
            try:
                scan_slot(bank, tenant_id, loan_type)
            except Exception:  # NEDEN: a problem with one slot must not hide the other five
                logger.exception("scan of %s/%s failed", tenant_id, loan_type)
                connection.close_if_unusable_or_obsolete()

    def _request_stop(self, signum, frame) -> None:
        self.stopping = True

    def _pause(self, seconds: float) -> None:
        """Sleep in short steps, so that a stop request is seen within a second."""
        end = time.monotonic() + seconds
        while not self.stopping and (left := end - time.monotonic()) > 0:
            time.sleep(min(left, 1))


def scan_slot(bank: BankClient, tenant_id: str, loan_type: str) -> None:
    """Queue a job if this slot needs one."""
    newest = newest_job(tenant_id, loan_type)
    if newest and newest.status in ACTIVE:
        return
    if newest and newest.status == SyncStatus.FAILED:
        # NEDEN the bank is not asked here: the retried job reads the manifest itself.
        if _retry_is_due(tenant_id, loan_type):
            requeue(newest, newest.trigger)
        return
    try:
        manifest = fetch_manifest(bank, tenant_id, loan_type)
    except BankError:
        # NEDEN a job: a failure is only visible to people as a job row. This job asks the bank
        # once more; if that fails too, it becomes the one FAILED row of this outage.
        logger.warning("no manifest for %s/%s", tenant_id, loan_type, exc_info=True)
        open_job(tenant_id, loan_type, SCHEDULED)
        return
    if manifest and is_new(manifest.version, tenant_id, loan_type, SCHEDULED):
        open_job(tenant_id, loan_type, SCHEDULED)


def _retry_is_due(tenant_id: str, loan_type: str) -> bool:
    state = DatasetState.objects.for_tenant(tenant_id).get(loan_type=loan_type)
    return state.next_retry_at is None or state.next_retry_at <= timezone.now()
