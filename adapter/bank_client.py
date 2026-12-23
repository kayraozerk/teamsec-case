"""HTTP client for the external bank (plan §4.1, §4.2, §4.6 rows 1-4).

NEDEN: the adapter only ever talks to the bank over HTTP. Bulk transfer uses the version-pinned
CSV snapshot (immutable, so credit and payment of one job can never mix versions); the JSON
endpoint is used only for small previews.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO
from urllib.parse import quote

import httpx

from adapter.tenancy import InvalidRequest, parse_loan_type

CHUNK = 1024 * 1024  # 1 MiB
# NEDEN: plan §4.2 "3 deneme (1, 2, 4 sn)": first try + 3 retries, waiting 1, 2, 4 s before
# each retry. No sleep after the last failure: it would only delay the FAILED result.
RETRY_DELAYS = (1, 2, 4)
DEFAULT_TIMEOUT = httpx.Timeout(connect=5, read=60, write=60, pool=5)
# NEDEN much shorter for the manifest: it is one tiny file, and one worker serves every bank. A
# bank that accepts the connection but never answers must not hold up the others for minutes.
MANIFEST_TIMEOUT = httpx.Timeout(5)
# NEDEN deadlines on top of the timeouts: a read timeout starts again with every byte received,
# so a bank that sends one byte every few seconds would never trigger it.
MANIFEST_DEADLINE_S = 10
MAX_MANIFEST_BYTES = 64 * 1024
# A file gets one minute plus its size at 128 KiB/s: 256 MiB may take about 35 minutes.
DOWNLOAD_BASE_S = 60
SLOWEST_BYTES_PER_S = 128 * 1024
LONGEST_DOWNLOAD_S = 2400
MAX_VERSION = 2**31 - 1  # the version is stored in PostgreSQL integer columns
FILES = ("credit", "payment")
TENANT_RE = re.compile(r"[A-Z0-9_]{1,32}")
SHA256_RE = re.compile(r"[0-9a-f]{64}")
# NEDEN 408/429: unlike other 4xx they mean "try again later", not "your request is wrong".
RETRY_STATUSES = (408, 429)


class BankError(Exception):
    """Base class; `code` is the stable job error code (plan §4.6)."""

    code = "BANK_UNAVAILABLE"


class BankUnavailable(BankError):
    code = "BANK_UNAVAILABLE"


class BankAuthError(BankError):
    code = "BANK_AUTH"


class TruncatedPayload(BankError):
    code = "TRUNCATED_PAYLOAD"


class VersionGone(BankError):
    code = "VERSION_GONE"


class UploadRefused(Exception):
    """The bank read the upload and said no; `reason` is the bank's own error code.

    NEDEN no BankError: those codes belong to sync jobs, and a job never uploads anything.
    """

    def __init__(self, reason: str):
        super().__init__(f"Bank refused the upload ({reason})")
        self.reason = reason


@dataclass(frozen=True)
class FileInfo:
    size: int
    sha256: str
    rows: int | None = None


@dataclass(frozen=True)
class Manifest:
    version: int
    files: dict[str, FileInfo]  # "credit" / "payment"


class _Retryable(Exception):
    pass


def _malformed(detail: str) -> BankUnavailable:
    # NEDEN BankUnavailable, not a new BANK_BAD_RESPONSE code: plan §4.6 fixes the list of job
    # error codes, and for the job the outcome is the same (the bank gave no usable answer,
    # live data stays). The message keeps the difference visible. Not retried.
    return BankUnavailable(f"Malformed bank response: {detail}")


def _is_int(value: Any, minimum: int) -> bool:
    # NEDEN type() not isinstance(): bool is an int subclass, and "5" / 5.9 must not pass.
    return type(value) is int and value >= minimum


def _json_object(content: bytes) -> dict:
    try:
        body = json.loads(content)
    except (ValueError, RecursionError):
        raise _malformed("body is not valid JSON") from None
    if not isinstance(body, dict):
        raise _malformed("body is not a JSON object")
    return body


def _parse_manifest(body: dict) -> Manifest:
    version, entries = body.get("version"), body.get("files")
    if not _is_int(version, 1) or version > MAX_VERSION or not isinstance(entries, dict):
        raise _malformed("manifest needs a valid integer 'version' and an object 'files'")
    files = {}
    for name in FILES:
        entry = entries.get(name)
        if not isinstance(entry, dict):
            raise _malformed(f"manifest has no entry for '{name}'")
        size, sha, rows = entry.get("bytes"), entry.get("sha256"), entry.get("rows")
        if not (
            _is_int(size, 0)
            and isinstance(sha, str)
            and SHA256_RE.fullmatch(sha)
            and (rows is None or _is_int(rows, 0))
        ):
            raise _malformed(f"manifest entry '{name}' has a missing or wrong-typed field")
        files[name] = FileInfo(size, sha, rows)
    return Manifest(version=version, files=files)


def _download_seconds(size: int) -> int:
    return min(DOWNLOAD_BASE_S + size // SLOWEST_BYTES_PER_S, LONGEST_DOWNLOAD_S)


def _check_file(file: str) -> None:
    if file not in FILES:
        raise InvalidRequest(f"file must be one of {', '.join(FILES)}")


class BankClient:
    def __init__(
        self,
        base_url: str,
        keys: dict[str, str],
        timeout: httpx.Timeout = DEFAULT_TIMEOUT,
        sleep: Callable[[float], None] = time.sleep,
        transport: httpx.BaseTransport | None = None,
        clock: Callable[[], float] = time.monotonic,
    ):
        # NEDEN transport param: tests inject httpx.MockTransport for fault injection.
        self._client = httpx.Client(
            base_url=base_url.rstrip("/"), timeout=timeout, transport=transport
        )
        self._keys = keys
        self._sleep = sleep
        self._clock = clock

    def close(self) -> None:
        self._client.close()

    # ---- internals -------------------------------------------------------------------
    def _url(self, tenant: str, loan_type: str, *tail: str) -> str:
        """The only place bank paths are built.

        NEDEN validate before building: a value like "../X" or "a?b" would change which
        endpoint we call while sending that tenant's key. Quoting is the second lock.
        """
        if not isinstance(tenant, str) or not TENANT_RE.fullmatch(tenant):
            raise InvalidRequest("tenant must match ^[A-Z0-9_]{1,32}$")
        if tenant not in self._keys:
            raise BankAuthError(f"No bank key configured for tenant {tenant}")
        segments = ("bank", tenant, parse_loan_type(loan_type), *tail)
        return "/" + "/".join(quote(s, safe="") for s in segments)

    def _headers(self, tenant: str) -> dict[str, str]:
        try:
            return {"X-Bank-Key": self._keys[tenant]}
        except KeyError:
            raise BankAuthError(f"No bank key configured for tenant {tenant}") from None

    @staticmethod
    def _check_status(response: httpx.Response) -> None:
        status = response.status_code
        if status in (401, 403):
            raise BankAuthError(f"Bank rejected the credential (HTTP {status})")
        if status == 404:
            raise VersionGone("Bank has no such snapshot (HTTP 404)")
        if status >= 500 or status in RETRY_STATUSES:
            raise _Retryable(f"Bank returned HTTP {status}")
        if status >= 400:
            raise BankUnavailable(f"Unexpected bank response (HTTP {status})")

    def _with_retry(self, attempt: Callable[[], Any], retry: bool = True) -> Any:
        """Retry ONLY connect errors, timeouts, 5xx, 408, 429; 1 try + 3 retries (waits 1, 2, 4 s).

        NEDEN: other 4xx are deterministic answers; repeating them only hides a config error.
        """
        last: Exception | None = None
        delays = (0, *RETRY_DELAYS) if retry else (0,)
        for delay in delays:
            if delay:
                self._sleep(delay)
            try:
                return attempt()
            except (_Retryable, httpx.TransportError) as exc:
                last = exc
            except httpx.DecodingError:
                raise _malformed("body does not match its Content-Encoding") from None
        raise BankUnavailable(f"Bank unavailable after {len(delays)} attempts: {last}")

    # ---- API -------------------------------------------------------------------------
    def get_manifest(self, tenant: str, loan_type: str, retry: bool = True) -> Manifest:
        """retry=False: one quick question; the caller asks again later by itself."""
        url = self._url(tenant, loan_type, "current", "manifest")

        def attempt() -> Manifest:
            deadline = self._clock() + MANIFEST_DEADLINE_S
            content = bytearray()
            with self._client.stream(
                "GET", url, headers=self._headers(tenant), timeout=MANIFEST_TIMEOUT
            ) as response:
                self._check_status(response)
                for chunk in response.iter_bytes():
                    content += chunk
                    if len(content) > MAX_MANIFEST_BYTES:
                        raise _malformed("manifest is too large")
                    if self._clock() > deadline:
                        raise _Retryable("manifest arrived too slowly")
            return _parse_manifest(_json_object(bytes(content)))

        return self._with_retry(attempt, retry)

    def download(
        self,
        tenant: str,
        loan_type: str,
        version: int,
        file: str,
        dest: Path,
        expected: FileInfo | None = None,
    ) -> Path:
        """Stream the version-pinned CSV to `dest`, verifying size and sha256 on the fly."""
        _check_file(file)
        if not _is_int(version, 1):
            raise InvalidRequest("version must be a positive integer")
        url = self._url(tenant, loan_type, "snapshots", str(version), f"{file}.csv")
        dest = Path(dest)
        part = dest.with_name(dest.name + ".part")
        # NEDEN `expected` param: the sync job already holds the manifest it decided on; passing
        # its FileInfo pins the check to that version even if the bank published a newer one.
        # Without it, size and sha256 come from the manifest, never from response headers:
        # headers describe what is being sent, not what was published.
        if expected is None:
            expected = self.get_manifest_for(tenant, loan_type, version, file)

        def mismatch(got: str) -> TruncatedPayload:
            return TruncatedPayload(
                f"{file}.csv v{version}: got {got}, expected {expected.size} bytes "
                "with the manifest sha256"
            )

        # NEDEN one deadline for all attempts together: this is how long a job can hang here.
        seconds = _download_seconds(expected.size)
        deadline = self._clock() + seconds

        def check_deadline() -> None:
            if self._clock() > deadline:
                raise BankUnavailable(f"{file}.csv v{version}: not complete after {seconds} s")

        # NEDEN two outcomes: a connection dropped short of Content-Length is a transport error,
        # retried, ending as BANK_UNAVAILABLE; a complete response with the wrong size or hash
        # is TRUNCATED_PAYLOAD and is not retried.
        def attempt() -> Path:
            check_deadline()
            digest, size = hashlib.sha256(), 0
            published = False
            try:
                with self._client.stream("GET", url, headers=self._headers(tenant)) as response:
                    self._check_status(response)
                    with part.open("wb") as out:
                        # NEDEN no chunk size: httpx would collect that many bytes first, and
                        # a slow trickle would not reach the deadline check for a long time.
                        for chunk in response.iter_bytes():
                            check_deadline()
                            size += len(chunk)
                            # NEDEN stop here, before writing: an endless or wrong stream
                            # must not fill the disk before we notice.
                            if size > expected.size:
                                raise mismatch(f"more than {expected.size} bytes")
                            out.write(chunk)
                            digest.update(chunk)
                if size != expected.size or digest.hexdigest() != expected.sha256:
                    raise mismatch(f"{size} bytes")
                os.replace(part, dest)  # NEDEN: dest appears only when complete and verified
                published = True
                return dest
            finally:
                # NEDEN finally, not a list of except clauses: disk full, Ctrl-C, decoding
                # errors and bugs must not leave a .part behind either.
                if not published:
                    part.unlink(missing_ok=True)

        return self._with_retry(attempt)

    def get_manifest_for(self, tenant: str, loan_type: str, version: int, file: str) -> FileInfo:
        """FileInfo of `file` for `version` (the manifest only describes the current one)."""
        _check_file(file)
        manifest = self.get_manifest(tenant, loan_type)
        if manifest.version != version:
            # NEDEN: only the current manifest exists; a pinned version that is no longer
            # current has no checksum to verify against, so it is treated as gone.
            raise VersionGone(f"Version {version} is no longer the current snapshot")
        return manifest.files[file]

    def upload(self, tenant: str, loan_type: str, credit: BinaryIO, payment: BinaryIO) -> dict:
        """Upload a CSV pair and publish it; returns the bank's answer (version, row counts).

        NEDEN open files, not bytes: httpx reads them in small pieces while it sends, so a
        256 MiB file never sits in memory.
        NEDEN no retry: if only the answer got lost, the version is already published, and a
        second try would publish it again.
        """
        url = self._url(tenant, loan_type, "uploads")
        # NEDEN fixed names: what the user called the files on their computer is nobody's business.
        files = {
            "credit": ("credit.csv", credit, "text/csv"),
            "payment": ("payment.csv", payment, "text/csv"),
        }
        try:
            response = self._client.post(
                url, params={"publish": "true"}, files=files, headers=self._headers(tenant)
            )
            if response.status_code in (400, 413):
                error = _json_object(response.content).get("error")
                reason = error.get("code") if isinstance(error, dict) else None
                raise UploadRefused(str(reason))
            self._check_status(response)
        except (_Retryable, httpx.TransportError) as exc:
            raise BankUnavailable(f"Upload failed: {type(exc).__name__}") from None
        except httpx.DecodingError:
            raise _malformed("body does not match its Content-Encoding") from None
        body = _json_object(response.content)
        if not all(_is_int(body.get(k), 0) for k in ("version", "credit_rows", "payment_rows")):
            raise _malformed("upload answer has a missing or wrong-typed field")
        return body

    def preview_json(self, tenant: str, loan_type: str, file: str, limit: int = 20) -> dict:
        """Small roundtrip via the bank's JSON endpoint (dashboard preview; never bulk)."""
        _check_file(file)
        url = self._url(tenant, loan_type, "current")

        def attempt() -> dict:
            response = self._client.get(
                url, params={"file": file, "limit": limit}, headers=self._headers(tenant)
            )
            self._check_status(response)
            body = _json_object(response.content)
            rows, cursor = body.get("rows"), body.get("next_cursor")
            if not (
                _is_int(body.get("version"), 1)
                and body.get("file") == file
                and isinstance(rows, list)
                and all(isinstance(row, dict) for row in rows)
                and (cursor is None or isinstance(cursor, str))
            ):
                raise _malformed("preview has a missing or wrong-typed field")
            return body

        return self._with_retry(attempt)
