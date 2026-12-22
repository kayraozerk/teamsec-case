"""All bank filesystem logic: uploads, atomic publish, manifest, paged reads.

Layout (plan §4.1):
    {root}/{tenant}/{loan_type}/uploads/{upload_id}/{credit,payment}.csv + meta.json
    {root}/{tenant}/{loan_type}/versions/{n}/{credit,payment}.csv + meta.json
    {root}/{tenant}/{loan_type}/manifest.json

The bank does structural checks only (non-empty, header with ';'); it never validates
financial content, so bad data reaches the adapter and is rejected there.
"""

import base64
import csv
import fcntl
import hashlib
import json
import os
import re
import shutil
import uuid
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

FILE_NAMES = ("credit", "payment")
KEEP_VERSIONS = 3
MAX_PAGE_LIMIT = 1000
_SAFE_NAME = re.compile(r"^[A-Za-z0-9_-]+$")
_UPLOAD_ID = re.compile(r"^[0-9a-f]{32}$")
_HEADER_CAP = 1 << 20


class InvalidCsv(ValueError):
    pass


class InvalidCursor(ValueError):
    pass


class UploadNotFound(LookupError):
    pass


class VersionGone(LookupError):
    pass


class CsvStats:
    """Streaming sha256 / byte / line counter. Rows = lines - header (CRLF safe)."""

    def __init__(self):
        self._sha = hashlib.sha256()
        self.bytes = 0
        self._lines = 0
        self._cur_nonblank = False
        self._head = bytearray()
        self._head_done = False

    def feed(self, chunk: bytes) -> None:
        if not chunk:
            return
        self._sha.update(chunk)
        self.bytes += len(chunk)
        # NEDEN count only non-blank lines: the JSON page endpoint skips blank lines, so
        # credit_rows/payment_rows must agree with the number of rows a client pages through.
        parts = chunk.split(b"\n")
        for i, part in enumerate(parts):
            if part.strip(b"\r"):
                self._cur_nonblank = True
            if i < len(parts) - 1:  # this part was terminated by a newline
                self._lines += self._cur_nonblank
                self._cur_nonblank = False
        if not self._head_done and len(self._head) < _HEADER_CAP:
            idx = chunk.find(b"\n")
            self._head += chunk if idx < 0 else chunk[:idx]
            self._head_done = idx >= 0

    def result(self, label: str) -> dict:
        if self.bytes == 0:
            raise InvalidCsv(f"{label} file is empty")
        if b";" not in self._head:
            raise InvalidCsv(f"{label} file has no header line with ';' delimiter")
        # NEDEN: a final line without trailing newline still counts as a line.
        lines = self._lines + self._cur_nonblank
        return {"rows": max(lines - 1, 0), "bytes": self.bytes, "sha256": self._sha.hexdigest()}


def encode_cursor(offset: int) -> str:
    return base64.urlsafe_b64encode(str(offset).encode()).decode().rstrip("=")


def decode_cursor(cursor: str) -> int:
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))
        offset = int(raw.decode("ascii"))
    except (ValueError, UnicodeError) as exc:
        raise InvalidCursor("cursor is not a valid opaque token") from exc
    if offset < 0:
        raise InvalidCursor("cursor is not a valid opaque token")
    return offset


def _atomic_write_json(path: Path, data: dict) -> None:
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)  # atomic on POSIX: readers see the old or the new manifest


class BankStorage:
    def __init__(self, root: Path | str):
        self.root = Path(root)

    def _base(self, tenant: str, loan_type: str) -> Path:
        # NEDEN: defence in depth; auth already restricts tenant/loan_type to known values.
        if not (_SAFE_NAME.match(tenant) and _SAFE_NAME.match(loan_type)):
            raise ValueError("unsafe path component")
        return self.root / tenant / loan_type

    # ---- uploads -------------------------------------------------------------------
    def create_upload(
        self, tenant: str, loan_type: str, streams: dict[str, Iterable[bytes]]
    ) -> dict:
        """Stream both files to disk. Raises InvalidCsv (and removes the upload) on bad input."""
        upload_id = uuid.uuid4().hex
        directory = self._base(tenant, loan_type) / "uploads" / upload_id
        directory.mkdir(parents=True)
        try:
            meta = {}
            for name in FILE_NAMES:
                stats = CsvStats()
                with open(directory / f"{name}.csv", "wb") as out:
                    for chunk in streams[name]:  # never .read() the whole file
                        stats.feed(chunk)
                        out.write(chunk)
                meta[name] = stats.result(name)
            (directory / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
        except BaseException:
            shutil.rmtree(directory, ignore_errors=True)
            raise
        return {"upload_id": upload_id, **meta}

    # ---- publish -------------------------------------------------------------------
    @contextmanager
    def _lock(self, base: Path) -> Iterator[None]:
        base.mkdir(parents=True, exist_ok=True)
        with open(base / ".lock", "a") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fh, fcntl.LOCK_UN)

    def _latest_version(self, base: Path) -> int:
        # NEDEN max(manifest, dirs): a crash between rename and manifest replace leaves an
        # unpublished dir n; the next publish must not collide with it.
        manifest = self.read_manifest_at(base)
        found = [int(p.name) for p in (base / "versions").glob("[0-9]*") if p.name.isdigit()]
        return max([manifest["version"] if manifest else 0, *found])

    def publish(self, tenant: str, loan_type: str, upload_id: str) -> dict:
        base = self._base(tenant, loan_type)
        if not _UPLOAD_ID.match(upload_id):
            raise UploadNotFound(upload_id)
        upload = base / "uploads" / upload_id
        with self._lock(base):
            if not upload.is_dir():
                raise UploadNotFound(upload_id)
            version = self._latest_version(base) + 1
            (base / "versions").mkdir(exist_ok=True)
            meta = json.loads((upload / "meta.json").read_text(encoding="utf-8"))
            os.rename(upload, base / "versions" / str(version))
            manifest = {
                "tenant": tenant,
                "loan_type": loan_type,
                "version": version,
                "published_at": datetime.now(UTC).isoformat(),
                "files": meta,
            }
            _atomic_write_json(base / "manifest.json", manifest)
            # NEDEN prune after the manifest: a reader never sees a manifest whose version
            # directory was already deleted.
            for old in (base / "versions").iterdir():
                if old.name.isdigit() and int(old.name) <= version - KEEP_VERSIONS:
                    shutil.rmtree(old, ignore_errors=True)
        return manifest

    # ---- reads ---------------------------------------------------------------------
    @staticmethod
    def read_manifest_at(base: Path) -> dict | None:
        try:
            return json.loads((base / "manifest.json").read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None

    def read_manifest(self, tenant: str, loan_type: str) -> dict | None:
        return self.read_manifest_at(self._base(tenant, loan_type))

    def file_path(self, tenant: str, loan_type: str, version: int, name: str) -> Path:
        if name not in FILE_NAMES:
            raise VersionGone("unknown file")
        path = self._base(tenant, loan_type) / "versions" / str(version) / f"{name}.csv"
        if not path.is_file():
            raise VersionGone(f"version {version} is not available")
        return path

    def read_page(self, path: Path, cursor: str | None, limit: int) -> tuple[list, str | None]:
        """Read up to `limit` rows from a byte-offset cursor: O(page), not O(file)."""
        limit = max(1, min(limit, MAX_PAGE_LIMIT))
        with open(path, "rb") as fh:
            header_raw = fh.readline()
            header_end = fh.tell()
            size = path.stat().st_size
            offset = decode_cursor(cursor) if cursor else header_end
            if offset < header_end or offset > size:
                raise InvalidCursor("cursor is out of range")
            if offset != header_end:
                # NEDEN: cursors we issue always follow a newline; anything else is hand-built
                # and would start mid-line and return garbled rows.
                fh.seek(offset - 1)
                if fh.read(1) != b"\n":
                    raise InvalidCursor("cursor is not a valid opaque token")
            header = next(csv.reader([header_raw.decode("utf-8-sig")], delimiter=";"))
            fh.seek(offset)
            rows: list[dict[str, str]] = []
            while len(rows) < limit:
                line = fh.readline()
                if not line:
                    break
                text = line.decode("utf-8", errors="replace").rstrip("\r\n")
                if not text:
                    continue
                # NEDEN line-based parse: bank CSVs have no embedded newlines in fields.
                values = next(csv.reader([text], delimiter=";"))
                values = (values + [""] * len(header))[: len(header)]
                rows.append(dict(zip(header, values, strict=True)))  # all values stay strings
            position = fh.tell()
        return rows, (encode_cursor(position) if position < size else None)
