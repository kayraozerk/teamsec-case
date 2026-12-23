"""Wrapper around the Rust `loan-normalizer` binary (plan §6.2, §4.6 rows 5, 8, 9).

NEDEN no Python fallback, ever (K28): two implementations drift apart; if the binary is
missing or crashes the job fails loudly and the live data stays untouched.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import signal
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import IO

from django.conf import settings

STDERR_TAIL = 2048


class NormalizerError(Exception):
    code = "PROCESSOR_ERROR"


class MissingBinary(NormalizerError):
    code = "PROCESSOR_ERROR"


class ProcessorError(NormalizerError):
    code = "PROCESSOR_ERROR"


class ProcessorTimeout(NormalizerError):
    code = "PROCESSOR_TIMEOUT"


@dataclass(frozen=True)
class NormalizerResult:
    exit_code: int  # 0 = ok (maybe warnings), 2 = data ERROR (caller rejects)
    report: dict


def _binary() -> str:
    return str(settings.LOAN_NORMALIZER_BIN)


def check_binary() -> str:
    """Resolve the configured binary; raise MissingBinary with a clear message otherwise."""
    configured = _binary()
    found = shutil.which(configured)  # handles both bare names (PATH) and explicit paths
    if not found or not os.access(found, os.X_OK):
        raise MissingBinary(
            f"loan-normalizer binary not found or not executable: {configured!r}. "
            "Build it (cargo build --release --locked) or set LOAN_NORMALIZER_BIN. "
            "There is no Python fallback."
        )
    return found


def _tail(stream: IO[bytes]) -> str:
    """Last STDERR_TAIL bytes of the child's stderr.

    NEDEN: stderr may quote data values from the input file. It is for job-level logs only and
    must never be returned by the API.
    """
    end = stream.seek(0, os.SEEK_END)
    stream.seek(max(0, end - STDERR_TAIL))
    return stream.read(STDERR_TAIL).decode("utf-8", "replace")


def _execute(args: list[str], timeout: float) -> tuple[int, str]:
    """Run the child in its own process group; return (exit code, stderr tail).

    NEDEN files instead of capture_output: a chatty child cannot grow the worker's memory,
    and a grandchild holding a pipe open cannot block us after the child is gone.
    """
    with tempfile.TemporaryFile() as stderr:
        try:
            # NEDEN list args, no shell: paths are never interpreted.
            proc = subprocess.Popen(  # noqa: S603
                args,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=stderr,
                start_new_session=True,
            )
        except OSError as exc:  # e.g. a binary built for another architecture
            raise ProcessorError(f"loan-normalizer could not start: {exc}") from exc
        try:
            code = proc.wait(timeout=timeout)
        except BaseException as exc:
            # NEDEN killpg: grandchildren die too. BaseException because the new session
            # does not receive the terminal's Ctrl-C, so we must kill it ourselves.
            # NEDEN PermissionError too: macOS raises it instead of ProcessLookupError when the
            # child exits right at the timeout and only its zombie is left in the group.
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
            if isinstance(exc, subprocess.TimeoutExpired):
                raise ProcessorTimeout(
                    f"loan-normalizer exceeded {timeout}s: {_tail(stderr)}"
                ) from exc
            raise
        return code, _tail(stderr)


def run_normalizer(
    loan_type: str,
    kind: str,
    input: Path,  # noqa: A002 - mirrors the CLI flag name
    output: Path,
    report: Path,
    extra_aliases: Path | None = None,
    timeout: float = 600,
) -> NormalizerResult:
    binary = check_binary()
    args = [
        binary,
        "--contract",
        str(settings.FIELDS_CONTRACT),
        "--loan-type",
        loan_type,
        "--kind",
        kind,
        "--input",
        str(input),
        "--output",
        str(output),
        "--report",
        str(report),
    ]
    if extra_aliases is not None:
        args += ["--extra-aliases", str(extra_aliases)]
    output, report = Path(output), Path(report)
    # NEDEN unlink first: a retried job reuses paths; a previous run's files must never be
    # taken for this run's result.
    output.unlink(missing_ok=True)
    report.unlink(missing_ok=True)
    ok = False
    try:
        code, stderr_tail = _execute(args, timeout)
        if code not in (0, 2):  # 3, any other code, or negative (killed by signal / crash)
            raise ProcessorError(f"loan-normalizer exit {code}: {stderr_tail}")
        try:
            data = json.loads(report.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ProcessorError(f"exit {code} but report unreadable: {exc}") from exc
        if not isinstance(data, dict):
            raise ProcessorError(f"exit {code} but report is not a JSON object")
        if code == 0 and not output.is_file():
            raise ProcessorError("exit 0 but no output file")
        ok = True
        return NormalizerResult(code, data)
    finally:
        # NEDEN: a killed or failed run leaves half-written output that must never be COPYed.
        if not ok:
            output.unlink(missing_ok=True)
