"""Temporary folders of the worker; they hold raw bank data and must not stay on the disk."""

from __future__ import annotations

import re
import shutil
import tempfile
from pathlib import Path

from django.db import connection

PREFIX = "teamsec-sync-"


def job_folder() -> tempfile.TemporaryDirectory:
    """A new folder for one job; use it in a `with`, which removes it however the job ends."""
    return tempfile.TemporaryDirectory(prefix=PREFIX, dir=_parent())


def remove_leftovers() -> None:
    """Delete the folders of a worker that was killed. Call it only while holding WorkerLock."""
    for folder in _parent().glob(f"{PREFIX}*"):
        shutil.rmtree(folder, ignore_errors=True)


def _parent() -> Path:
    # NEDEN one parent per database: the worker lock is per database too, so every folder in
    # here belongs to us or to a dead worker. Workers of other databases have their own parent.
    db = connection.settings_dict
    name = re.sub(r"[^A-Za-z0-9_]+", "-", f"{db['HOST']}-{db['PORT']}-{db['NAME']}")
    parent = Path(tempfile.gettempdir()) / f"teamsec-worker-{name}"
    parent.mkdir(mode=0o700, exist_ok=True)
    return parent
