"""WP10: nobody waits too long, and there is only one worker (virtual clock where time matters)."""

import os
import subprocess
import sys
import tempfile

import httpx
import psycopg
import pytest
from django.core.management import CommandError, call_command
from django.db import connection
from django.utils import timezone

from adapter import workspace
from adapter.bank_client import BankClient
from adapter.job_queue import claim_next_job, fail_job, open_job, request_sync, requeue
from adapter.management.commands import sync_worker
from adapter.models import DatasetState, SyncJob
from adapter.worker_lock import LOCK_KEY, AnotherWorker, WorkerLock
from scripts.check_rust_real import resolve_binary
from tests.publish_helpers import running_job, slot_state
from tests.sync_helpers import KEYS, VALID, fake_bank, second_connection, snapshot_handler

pytestmark = [
    pytest.mark.django_db(transaction=True, available_apps=["adapter"]),
    pytest.mark.usefixtures("seeded_db"),
    pytest.mark.skipif(resolve_binary() is None, reason="loan-normalizer binary not built"),
]


class FakeTime:
    """Stands in for the `time` module of sync_worker: sleeping only moves the clock."""

    def __init__(self):
        self.now = 1000.0
        self.at = {}  # {virtual time: function to call once}

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds
        for moment in [m for m in self.at if m <= self.now]:
            self.at.pop(moment)()


@pytest.fixture
def clock(monkeypatch):
    clock = FakeTime()
    monkeypatch.setattr(sync_worker, "time", clock)
    monkeypatch.setattr(sync_worker.signal, "signal", lambda *args: None)  # keep pytest's own
    return clock


@pytest.fixture
def worker():
    """A command that is ready to scan and drain, without its endless loop."""
    command = sync_worker.Command()
    command.stopping = command.must_clean_up = False
    command.lock = WorkerLock()
    yield command
    command.lock.release()


def _use_bank(monkeypatch, client):
    monkeypatch.setattr(sync_worker, "BankClient", lambda *args: client)
    return client


def _bank_with(version=1, calls=None):
    return fake_bank(snapshot_handler(VALID, version, calls=calls))


def _nothing_published(calls=None):
    def handler(request):
        if calls is not None:
            calls.append(request.url.path)
        return httpx.Response(404)

    return fake_bank(handler)


def _kill_django_connection():
    # 5000: wait up to 5 s until the session has really ended.
    with connection.cursor() as cur:
        cur.execute("SELECT pg_backend_pid()")
        pid = cur.fetchone()[0]
    with second_connection() as other:
        other.execute("SELECT pg_terminate_backend(%s, 5000)", [pid])


# ---- fairness between tenants ------------------------------------------------------------
def _run_forever_with_busy_tenant(monkeypatch, clock, job_seconds, until):
    """BANK001 asks again as soon as its job is done. Returns the times of the scans."""
    command, scans = sync_worker.Command(), []
    original_scan = sync_worker.Command.scan_all

    def job_then_ask_again(job, bank):
        clock.now += job_seconds
        SyncJob.unscoped.filter(pk=job.pk).update(status="UNCHANGED")
        request_sync("BANK001", "RETAIL")
        if clock.now > until:
            command.stopping = True

    def scan(self, bank):
        scans.append(clock.now)
        original_scan(self, bank)

    monkeypatch.setattr(sync_worker, "run_job", job_then_ask_again)
    monkeypatch.setattr(sync_worker.Command, "scan_all", scan)
    request_sync("BANK001", "RETAIL")
    call_command(command, interval=30)
    return scans


def test_busy_tenant_does_not_stop_the_scan(monkeypatch, clock):
    _use_bank(monkeypatch, _nothing_published())
    scans = _run_forever_with_busy_tenant(monkeypatch, clock, job_seconds=2, until=1200)
    gaps = [later - earlier for earlier, later in zip(scans, scans[1:], strict=False)]
    assert len(scans) >= 6 and max(gaps) <= 35


def test_drain_leaves_when_the_next_scan_is_due(monkeypatch, clock, worker):
    ran = []
    monkeypatch.setattr(sync_worker, "run_job", lambda job, bank: ran.append(1) or clock.sleep(20))
    for tenant in ("BANK001", "BANK002", "BANK003"):
        open_job(tenant, "RETAIL", "MANUAL")
    worker.drain(None, until=clock.now + 30)
    assert len(ran) == 2  # after 40 s; the third job runs between the slots of the scan


def test_once_ends_although_new_jobs_keep_arriving(monkeypatch):
    _use_bank(monkeypatch, _nothing_published())
    ran = []

    def job_then_ask_again(job, bank):
        ran.append(job.pk)
        assert len(ran) < 20, "endless round"
        SyncJob.unscoped.filter(pk=job.pk).update(status="UNCHANGED")
        request_sync("BANK001", "RETAIL")

    monkeypatch.setattr(sync_worker, "run_job", job_then_ask_again)
    request_sync("BANK001", "RETAIL")
    call_command("sync_worker", "--once")
    assert len(ran) <= 7  # one between two slots, then the one that was waiting


def test_tenant_that_asks_again_stands_behind_the_others():
    for tenant in ("BANK001", "BANK002", "BANK003"):
        request_sync(tenant, "RETAIL")
    order = []
    for _ in range(4):
        job = claim_next_job()
        order.append(job.tenant_id)
        SyncJob.unscoped.filter(pk=job.pk).update(status="UNCHANGED")
        request_sync("BANK001", "RETAIL")
    assert order == ["BANK001", "BANK002", "BANK003", "BANK001"]


def test_retried_job_goes_to_the_end_of_the_queue():
    failed = open_job("BANK001", "RETAIL", "SCHEDULED")
    fail_job(claim_next_job(), "BANK_UNAVAILABLE")
    request_sync("BANK002", "RETAIL")
    failed.refresh_from_db()
    requeue(failed, "SCHEDULED")
    assert [claim_next_job().tenant_id for _ in range(2)] == ["BANK002", "BANK001"]


# ---- a silent bank -----------------------------------------------------------------------
def test_silent_bank_does_not_hold_up_the_others(monkeypatch, clock):
    asked = []
    good = snapshot_handler(VALID, 1)

    def handler(request):
        if "BANK003/RETAIL" in request.url.path:
            return good(request)
        asked.append(request.url.path)
        clock.now += request.extensions["timeout"]["read"]
        raise httpx.ReadTimeout("no answer")

    client = BankClient(
        "http://bank.test", KEYS, sleep=clock.sleep, transport=httpx.MockTransport(handler)
    )
    _use_bank(monkeypatch, client)
    original, started = sync_worker.run_job, []
    monkeypatch.setattr(
        sync_worker,
        "run_job",
        lambda job, bank: started.append((job.tenant_id, clock.now - 1000)) or original(job, bank),
    )
    request_sync("BANK003", "RETAIL")
    call_command("sync_worker", "--once")

    assert started == [("BANK003", 5)]  # after the first silent slot, not after all of them
    assert clock.now - 1000 <= 30
    assert len(asked) == len(set(asked)) == 5  # the same question is not repeated at once
    failed = SyncJob.unscoped.filter(status="FAILED", error_code="BANK_UNAVAILABLE", attempts=1)
    assert failed.count() == 5  # people can still see the outage


def test_corrected_bank_key_heals_by_itself(monkeypatch):
    _use_bank(monkeypatch, fake_bank(lambda request: httpx.Response(403)))
    call_command("sync_worker", "--once")
    assert SyncJob.unscoped.filter(error_code="BANK_AUTH").count() == 6
    DatasetState.unscoped.update(next_retry_at=timezone.now())
    _use_bank(
        monkeypatch,
        fake_bank(
            lambda r: (
                snapshot_handler(VALID, 1)(r)
                if "BANK001/RETAIL" in r.url.path
                else httpx.Response(404)
            )
        ),
    )
    call_command("sync_worker", "--once")
    assert slot_state().active_version == 1


# ---- the loop ----------------------------------------------------------------------------
def test_bank_is_asked_only_every_interval(monkeypatch, clock):
    calls, command = [], sync_worker.Command()
    _use_bank(monkeypatch, _nothing_published(calls))
    clock.at[1065.0] = lambda: setattr(command, "stopping", True)
    call_command(command, interval=30)
    assert len(calls) == 3 * 6  # at 0, 30 and 60 s


def test_queue_is_polled_every_second(monkeypatch, clock):
    _use_bank(monkeypatch, _nothing_published())
    command, started = sync_worker.Command(), []

    def note(job, bank):
        started.append(clock.now)
        command.stopping = True

    monkeypatch.setattr(sync_worker, "run_job", note)
    clock.at[1005.0] = lambda: request_sync("BANK001", "RETAIL")
    call_command(command, interval=30)
    assert started[0] <= 1007


def test_stop_request_ends_the_scan(monkeypatch, worker):
    calls = []

    def handler(request):
        calls.append(request.url.path)
        worker.stopping = True
        return httpx.Response(404)

    worker.scan_all(fake_bank(handler))
    assert len(calls) == 1


def test_scan_goes_on_after_a_lost_connection(monkeypatch):
    _use_bank(monkeypatch, _bank_with())
    original = sync_worker.newest_job

    def lose_connection_once(*slot):
        monkeypatch.setattr(sync_worker, "newest_job", original)
        _kill_django_connection()
        return original(*slot)

    monkeypatch.setattr(sync_worker, "newest_job", lose_connection_once)
    call_command("sync_worker", "--once")
    # BANK001/COMMERCIAL, the first slot, had bad luck; all the others were asked.
    assert set(SyncJob.unscoped.values_list("tenant_id", "loan_type")) == {
        ("BANK001", "RETAIL"),
        *((t, lt) for t in ("BANK002", "BANK003") for lt in ("RETAIL", "COMMERCIAL")),
    }


def test_loop_goes_on_after_a_lost_connection(monkeypatch, clock):
    _use_bank(monkeypatch, _bank_with())
    command = sync_worker.Command()
    original = sync_worker.Command.scan_all

    def lose_connection_once(self, bank):
        monkeypatch.setattr(sync_worker.Command, "scan_all", original)
        _kill_django_connection()
        original(self, bank)

    monkeypatch.setattr(sync_worker.Command, "scan_all", lose_connection_once)
    clock.at[1050.0] = lambda: setattr(command, "stopping", True)
    call_command(command, interval=10)
    assert slot_state().active_version == 1


# ---- only one worker ---------------------------------------------------------------------
def _take_lock(session):
    assert session.execute("SELECT pg_try_advisory_lock(%s)", [LOCK_KEY]).fetchone()[0]


def test_second_worker_exits_and_touches_nothing():
    job = running_job("BANK001", "RETAIL")
    with second_connection(autocommit=True) as live_worker:
        _take_lock(live_worker)
        done = subprocess.run(  # noqa: S603 - our own command
            [sys.executable, "manage.py", "sync_worker", "--once"],
            env=os.environ | {"POSTGRES_DB": connection.settings_dict["NAME"]},
            capture_output=True,
            text=True,
            timeout=60,
        )
    assert done.returncode == 1
    assert "another sync_worker is already running" in done.stderr
    assert "Traceback" not in done.stderr
    job.refresh_from_db()
    assert job.status == "RUNNING"  # not reaped


def _break_lock_session(lock):
    pid = lock._session.info.backend_pid
    with second_connection() as other:
        other.execute("SELECT pg_terminate_backend(%s, 5000)", [pid])


def test_lost_lock_is_taken_again(worker):
    worker.take_over()
    _break_lock_session(worker.lock)
    orphan = running_job("BANK001", "RETAIL")  # e.g. of a worker that ran in between
    worker.take_over()
    orphan.refresh_from_db()
    assert orphan.error_code == "ABANDONED"
    with second_connection(autocommit=True) as other, pytest.raises(AssertionError):
        _take_lock(other)  # we really hold it again


def test_worker_ends_if_another_one_took_the_lost_lock(monkeypatch, clock):
    _use_bank(monkeypatch, _nothing_published())
    command = sync_worker.Command()
    with second_connection(autocommit=True) as other:

        def lose_the_lock():
            _break_lock_session(command.lock)
            other.execute("SELECT pg_advisory_lock(%s)", [LOCK_KEY])
            running_job("BANK001", "RETAIL")  # the other worker's

        clock.at[1005.0] = lose_the_lock
        clock.at[1200.0] = lambda: setattr(command, "stopping", True)
        with pytest.raises(AnotherWorker):
            call_command(command, interval=30)
    assert SyncJob.unscoped.get().status == "RUNNING"


# ---- leftover folders --------------------------------------------------------------------
def test_startup_removes_only_our_own_leftovers(tmp_path, monkeypatch):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    _use_bank(monkeypatch, _nothing_published())
    leftover = workspace._parent() / "teamsec-sync-dead"
    foreign = tmp_path / "teamsec-worker-other-database" / "teamsec-sync-busy"
    old_style = tmp_path / "teamsec-sync-elsewhere"
    for folder in (leftover, foreign, old_style):
        folder.mkdir(parents=True)
        (folder / "credit.raw").write_text("x")

    with second_connection(autocommit=True) as live_worker:
        _take_lock(live_worker)
        with pytest.raises(AnotherWorker):
            call_command("sync_worker", "--once")
        assert leftover.exists()  # it may belong to the live worker
        live_worker.execute("SELECT pg_advisory_unlock_all()")

    call_command("sync_worker", "--once")
    assert not leftover.exists()
    assert foreign.exists() and old_style.exists()


def test_every_database_has_its_own_folder(tmp_path, monkeypatch):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    parents = set()
    for name in ("team_a", "team-a", "team_b"):
        monkeypatch.setitem(connection.settings_dict, "NAME", name)
        parents.add(workspace._parent())
    assert len(parents) == 3


def test_unreachable_database_at_startup_is_a_short_message(monkeypatch):
    def refuse(self):
        raise psycopg.OperationalError("connection refused")

    monkeypatch.setattr(WorkerLock, "ensure", refuse)
    with pytest.raises(CommandError, match="cannot use the database"):
        call_command("sync_worker", "--once")
