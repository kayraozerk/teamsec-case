"""Only one sync_worker per database, guaranteed by PostgreSQL.

NEDEN: a starting worker closes every RUNNING job as ABANDONED (job_queue.reap_abandoned). That
is only right if no other worker is alive, also not a `sync_worker --once` in a second terminal.

NEDEN a session advisory lock: PostgreSQL drops it the moment the session ends, even after
kill -9, so there is no lock file to clean up. publish() does not rely on it; it has its own row
lock and version check (K17).
"""

from __future__ import annotations

import psycopg
from django.core.management.base import CommandError
from django.db import connection

LOCK_KEY = 7_310_001  # any fixed number; nothing else in this database uses advisory locks
# Notice a silently dead network within seconds instead of the operating system's minutes.
KEEPALIVE = {
    "keepalives_idle": 10,
    "keepalives_interval": 5,
    "keepalives_count": 3,
    "tcp_user_timeout": 15_000,
}


class AnotherWorker(CommandError):
    """CommandError: manage.py prints the message and exits with code 1."""


class WorkerLock:
    def __init__(self) -> None:
        self._session: psycopg.Connection | None = None

    def ensure(self) -> bool:
        """Hold the lock, or raise AnotherWorker. True = it was newly taken in this call."""
        if self._session is not None and self._is_alive():
            return False  # the session lives, so the lock is still ours
        self.release()
        # NEDEN a connection of its own: Django closes and reopens its connection as it likes,
        # and the lock would silently be gone with it.
        # NEDEN autocommit: an open transaction for days would stop VACUUM from cleaning up.
        params = connection.get_connection_params() | KEEPALIVE
        session = connection.get_new_connection(params)
        session.autocommit = True
        if not session.execute("SELECT pg_try_advisory_lock(%s)", [LOCK_KEY]).fetchone()[0]:
            session.close()
            raise AnotherWorker("another sync_worker is already running on this database")
        self._session = session
        return True

    def release(self) -> None:
        if self._session is None:
            return
        try:
            # NEDEN unlock before close: close() does not wait until the server has ended the
            # session, and the next worker could still find the lock taken.
            self._session.execute("SELECT pg_advisory_unlock(%s)", [LOCK_KEY])
        except psycopg.Error:
            pass  # the session is dead, and the lock with it
        self._session.close()
        self._session = None

    def _is_alive(self) -> bool:
        try:
            self._session.execute("SELECT 1")
        except psycopg.Error:
            return False
        return True
