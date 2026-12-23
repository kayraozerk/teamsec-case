"""What a failure is called, what people see and what is logged (table in plan §4.6)."""

from __future__ import annotations

from pathlib import Path

from django.conf import settings
from django.db import Error as DbError
from psycopg.errors import LockNotAvailable

from adapter.bank_client import BankError
from adapter.normalizer import NormalizerError

# NEDEN fixed texts: str(exception) can quote cell values (Rust's stderr, PostgreSQL's DETAIL).
# The API shows ctl_sync_job.error_message, so only text that was written here is ever stored.
MESSAGES = {
    "BANK_UNAVAILABLE": "The bank could not be reached or gave no usable answer.",
    "BANK_AUTH": "The bank refused the adapter's credential.",
    "TRUNCATED_PAYLOAD": "A downloaded file does not match the bank's manifest.",
    "VERSION_GONE": "The bank no longer offers this snapshot.",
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


def error_code(exc: Exception) -> str:
    """The stable code for ctl_sync_job.error_code."""
    if isinstance(exc, BankError | NormalizerError):
        return exc.code
    if isinstance(exc.__cause__, LockNotAvailable):  # Django keeps psycopg's error as the cause
        return "LOCK_TIMEOUT"
    if isinstance(exc, DbError | OSError):  # COPY failed, connection lost, disk full
        return "STORAGE_ERROR"
    return "INTERNAL_ERROR"


def describe(exc: BaseException) -> str:
    """For the log: 'DataError <- NumericValueOutOfRange at staging.py:55'.

    NEDEN not the text of the exception: see MESSAGES. Type and place are enough to find the
    line of code. The full text is logged at DEBUG level only.
    """
    names = type(exc).__name__
    if exc.__cause__ is not None:
        names += f" <- {type(exc.__cause__).__name__}"
    trace = exc.__traceback__
    place = "unknown place"
    while trace is not None:
        path = Path(trace.tb_frame.f_code.co_filename)
        # The last frame in our own code says more than one deep inside a library.
        if path.is_relative_to(settings.BASE_DIR) and "site-packages" not in path.parts:
            place = f"{path.name}:{trace.tb_lineno}"
        trace = trace.tb_next
    return f"{names} at {place}"
