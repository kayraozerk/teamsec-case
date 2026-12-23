"""WP09b bank client: real HTTP against the in-repo simulated bank + fault injection."""

import hashlib
import io
import threading
from socketserver import ThreadingMixIn
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer, make_server

import httpx
import pytest
from django.core.handlers.wsgi import WSGIHandler
from django.test import override_settings

from adapter.bank_client import (
    CHUNK,
    BankAuthError,
    BankClient,
    BankUnavailable,
    FileInfo,
    TruncatedPayload,
    VersionGone,
)
from adapter.tenancy import InvalidRequest

KEYS = {"BANK001": "k-one"}
CREDIT = b"loan_no;amount\r\nL1;100,50\r\nL2;200\r\n" * 5000  # > 1 chunk-ish, multi-read
PAYMENT = b"loan_no;seq\r\nL1;1\r\nL1;2\r\n"


class _Server(ThreadingMixIn, WSGIServer):
    daemon_threads = True


class _Quiet(WSGIRequestHandler):
    def log_message(self, *args):
        pass


@pytest.fixture
def live_bank(tmp_path):
    with override_settings(
        ROOT_URLCONF="config.urls_bank",
        BANK_STORAGE=tmp_path,
        BANK_KEYS=KEYS,
        APPEND_SLASH=False,
        ALLOWED_HOSTS=["*"],
        MIDDLEWARE=[],
    ):
        server = make_server("127.0.0.1", 0, WSGIHandler(), _Server, _Quiet)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            server.server_close()


def _publish(base_url):
    files = {"credit": ("credit.csv", io.BytesIO(CREDIT)), "payment": ("payment.csv", PAYMENT)}
    r = httpx.post(
        f"{base_url}/bank/BANK001/RETAIL/uploads?publish=true",
        files=files,
        headers={"X-Bank-Key": "k-one"},
    )
    assert r.status_code == 201, r.text
    return r.json()["version"]


def _mock(handler, sleeps=None):
    sleeps = sleeps if sleeps is not None else []
    client = BankClient(
        "http://bank.test", KEYS, sleep=sleeps.append, transport=httpx.MockTransport(handler)
    )
    return client, sleeps


def _manifest_json(body: bytes):
    entry = {"rows": 1, "bytes": len(body), "sha256": hashlib.sha256(body).hexdigest()}
    return {"version": 1, "files": {"credit": dict(entry), "payment": dict(entry)}}


def _serving(body: bytes, snapshot):
    """Mock bank: a correct manifest for `body`, `snapshot()` for the CSV."""

    def handler(request):
        if request.url.path.endswith("/manifest"):
            return httpx.Response(200, json=_manifest_json(body))
        return snapshot()

    return _mock(handler)


def test_fetch_over_http_live_server(live_bank, tmp_path):
    version = _publish(live_bank)
    client = BankClient(live_bank, KEYS)
    manifest = client.get_manifest("BANK001", "RETAIL")
    assert manifest.version == version
    (tmp_path / "out").mkdir()
    dest = client.download("BANK001", "RETAIL", version, "credit", tmp_path / "out" / "c.csv")
    assert dest.read_bytes() == CREDIT
    assert manifest.files["credit"].sha256 == hashlib.sha256(CREDIT).hexdigest()
    assert not list((tmp_path / "out").glob("*.part"))


def test_json_endpoint_roundtrip_small(live_bank):
    _publish(live_bank)
    body = BankClient(live_bank, KEYS).preview_json("BANK001", "RETAIL", "payment", limit=2)
    assert body["file"] == "payment"
    assert len(body["rows"]) == 2
    assert body["rows"][0]["loan_no"] == "L1"  # all values are strings


def test_truncated_download_detected(tmp_path):
    full = b"a;b\r\n1;2\r\n3;4\r\n"

    def handler(request):
        if request.url.path.endswith("/manifest"):
            return httpx.Response(200, json=_manifest_json(full))
        return httpx.Response(200, content=full[:-5])  # shorter than the manifest says

    client, sleeps = _mock(handler)
    dest = tmp_path / "credit.csv"
    with pytest.raises(TruncatedPayload) as exc:
        client.download("BANK001", "RETAIL", 1, "credit", dest)
    assert exc.value.code == "TRUNCATED_PAYLOAD"
    assert not dest.exists() and not (tmp_path / "credit.csv.part").exists()
    assert sleeps == []  # not retried: the bank answered, the answer is wrong


def test_retry_on_5xx_then_fail():
    calls = []

    def handler(request):
        calls.append(request.url.path)
        return httpx.Response(503)

    client, sleeps = _mock(handler)
    with pytest.raises(BankUnavailable) as exc:
        client.get_manifest("BANK001", "RETAIL")
    assert exc.value.code == "BANK_UNAVAILABLE"
    assert len(calls) == 4  # first try + 3 retries
    assert sleeps == [1, 2, 4]  # no sleep after the final failure


def test_bank_auth_error_no_retry():
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(403, json={"error": "FORBIDDEN_TENANT"})

    client, sleeps = _mock(handler)
    with pytest.raises(BankAuthError) as exc:
        client.get_manifest("BANK001", "RETAIL")
    assert exc.value.code == "BANK_AUTH"
    assert len(calls) == 1 and sleeps == []


def test_version_gone(live_bank, tmp_path):
    version = _publish(live_bank)
    client = BankClient(live_bank, KEYS)
    with pytest.raises(VersionGone) as exc:
        client.download("BANK001", "RETAIL", version + 5, "credit", tmp_path / "c.csv")
    assert exc.value.code == "VERSION_GONE"

    def handler(request):  # bank prunes the snapshot after the manifest was read
        if request.url.path.endswith("/manifest"):
            return httpx.Response(200, json=_manifest_json(b"x"))
        return httpx.Response(404, json={"error": "VERSION_GONE"})

    mocked, sleeps = _mock(handler)
    with pytest.raises(VersionGone):
        mocked.download("BANK001", "RETAIL", 1, "credit", tmp_path / "d.csv")
    assert sleeps == []


def test_partial_file_not_left_behind(tmp_path):
    body = b"a;b\r\n1;2\r\n"

    class Dropping(httpx.SyncByteStream):
        def __iter__(self):
            yield body[:4]
            raise httpx.ReadError("connection reset")

    def handler(request):
        if request.url.path.endswith("/manifest"):
            return httpx.Response(200, json=_manifest_json(body))
        return httpx.Response(200, stream=Dropping())

    client, sleeps = _mock(handler)
    dest = tmp_path / "credit.csv"
    with pytest.raises(BankUnavailable):
        client.download("BANK001", "RETAIL", 1, "credit", dest)
    assert sleeps == [1, 2, 4]
    assert list(tmp_path.iterdir()) == []  # neither dest nor .part


# ---- review fixes -----------------------------------------------------------------------
@pytest.mark.parametrize(
    ("error", "raised"),
    [
        (OSError("disk full"), OSError),
        (KeyboardInterrupt(), KeyboardInterrupt),
        (httpx.DecodingError("bad gzip"), BankUnavailable),
        (RuntimeError("bug"), RuntimeError),
    ],
)
def test_part_removed_on_any_failure(tmp_path, error, raised):
    body = b"x" * (2 * CHUNK)
    seen = []

    class Failing(httpx.SyncByteStream):
        def __iter__(self):
            yield body[:CHUNK]
            seen.extend(p.name for p in tmp_path.iterdir())  # .part exists mid-stream
            raise error

    client, _ = _serving(body, lambda: httpx.Response(200, stream=Failing()))
    with pytest.raises(raised):
        client.download("BANK001", "RETAIL", 1, "credit", tmp_path / "c.csv")
    assert seen == ["c.csv.part"]
    assert list(tmp_path.iterdir()) == []


def test_oversized_stream_stops_early(tmp_path):
    pulled = []

    class Endless(httpx.SyncByteStream):
        def __iter__(self):
            while len(pulled) < 1000:  # safety stop: a broken cap must not hang the test
                pulled.append(1)
                yield b"x" * CHUNK

    client, sleeps = _serving(b"x" * 10, lambda: httpx.Response(200, stream=Endless()))
    with pytest.raises(TruncatedPayload):
        client.download("BANK001", "RETAIL", 1, "credit", tmp_path / "c.csv")
    assert len(pulled) <= 2 and sleeps == []
    assert list(tmp_path.iterdir()) == []


def test_expected_none_trusts_manifest_not_headers(tmp_path):
    full = b"a;b\r\n1;2\r\n"
    short = full[:-3]
    lying = {"X-SHA256": hashlib.sha256(short).hexdigest(), "Content-Length": str(len(short))}

    client, _ = _serving(full, lambda: httpx.Response(200, content=short, headers=lying))
    with pytest.raises(TruncatedPayload):
        client.download("BANK001", "RETAIL", 1, "credit", tmp_path / "c.csv")

    client, _ = _serving(full, lambda: httpx.Response(200, content=full))
    dest = client.download("BANK001", "RETAIL", 1, "credit", tmp_path / "c.csv", expected=None)
    assert dest.read_bytes() == full


def test_right_size_wrong_content_rejected(tmp_path):
    body = b"a;b\r\n1;2\r\n"
    client, sleeps = _serving(body, lambda: httpx.Response(200, content=body[::-1]))
    with pytest.raises(TruncatedPayload):
        client.download("BANK001", "RETAIL", 1, "credit", tmp_path / "c.csv")
    assert sleeps == []
    assert list(tmp_path.iterdir()) == []  # neither dest nor .part


def test_retry_after_dropped_connection_verifies(tmp_path):
    body = b"x" * CHUNK + b"tail"
    attempts = []

    class DropsOnce(httpx.SyncByteStream):
        def __iter__(self):
            attempts.append(1)
            yield body[:CHUNK]  # a whole chunk, so it is hashed before the drop
            if len(attempts) == 1:
                raise httpx.ReadError("connection reset")
            yield body[CHUNK:]

    client, sleeps = _serving(body, lambda: httpx.Response(200, stream=DropsOnce()))
    dest = client.download("BANK001", "RETAIL", 1, "credit", tmp_path / "c.csv")
    assert dest.read_bytes() == body
    assert len(attempts) == 2 and sleeps == [1]
    assert list(tmp_path.iterdir()) == [dest]


def _broken_manifest(path, value):
    body = _manifest_json(b"x")
    target = body
    for key in path[:-1]:
        target = target[key]
    if value is None:
        del target[path[-1]]
    else:
        target[path[-1]] = value
    return httpx.Response(200, json=body)


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, content=b"<html>oops"),
        httpx.Response(200, content=b"\xff\xfe\x00"),
        httpx.Response(200, json=[1]),
        _broken_manifest(["version"], None),
        _broken_manifest(["version"], "1"),
        _broken_manifest(["files"], []),
        _broken_manifest(["files", "payment"], None),
        _broken_manifest(["files", "credit", "bytes"], "1"),
        _broken_manifest(["files", "credit", "sha256"], 7),
        _broken_manifest(["files", "credit", "rows"], True),
    ],
)
def test_malformed_200_is_mapped_error(response):
    client, sleeps = _mock(lambda request: response)
    with pytest.raises(BankUnavailable, match="Malformed") as exc:
        client.get_manifest("BANK001", "RETAIL")
    assert exc.value.code == "BANK_UNAVAILABLE"
    assert sleeps == []


@pytest.mark.parametrize(
    "payload",
    [
        b"not json",
        b"{}",
        b'{"version": 1, "file": "credit", "rows": {}}',
        b'{"version": 1, "file": "credit", "rows": [1]}',
        b'{"version": 1, "file": "credit", "rows": [], "next_cursor": 5}',
    ],
)
def test_malformed_preview_is_mapped_error(payload):
    client, _ = _mock(lambda request: httpx.Response(200, content=payload))
    with pytest.raises(BankUnavailable, match="Malformed") as exc:
        client.preview_json("BANK001", "RETAIL", "credit")
    assert exc.value.code == "BANK_UNAVAILABLE"


@pytest.mark.parametrize(
    ("tenant", "loan_type", "version", "file"),
    [
        ("../BANK002", "RETAIL", 1, "credit"),
        ("BANK001\n", "RETAIL", 1, "credit"),
        ("bank001", "RETAIL", 1, "credit"),
        ("BANK001", "RETAIL/x", 1, "credit"),
        ("BANK001", "RETAIL", 0, "credit"),
        ("BANK001", "RETAIL", True, "credit"),
        ("BANK001", "RETAIL", "1", "credit"),
        ("BANK001", "RETAIL", 1, "../credit"),
    ],
)
def test_unsafe_url_parts_never_sent(tmp_path, tenant, loan_type, version, file):
    calls = []
    client, _ = _mock(lambda request: calls.append(1) or httpx.Response(200))
    info = FileInfo(1, "0" * 64)
    with pytest.raises(InvalidRequest):
        client.download(tenant, loan_type, version, file, tmp_path / "c.csv", expected=info)
    assert calls == []


def test_unsafe_url_parts_in_manifest_and_preview():
    calls = []
    client, _ = _mock(lambda request: calls.append(1) or httpx.Response(200))
    with pytest.raises(InvalidRequest):
        client.get_manifest("BANK001", "..")
    with pytest.raises(InvalidRequest):
        client.preview_json("BANK001", "RETAIL", "other")
    with pytest.raises(BankAuthError):  # well-formed, but no key for it
        client.get_manifest("BANK999", "RETAIL")
    assert calls == []


@pytest.mark.parametrize("status", [408, 429])
def test_408_429_are_retried(status):
    client, sleeps = _mock(lambda request: httpx.Response(status))
    with pytest.raises(BankUnavailable):
        client.get_manifest("BANK001", "RETAIL")
    assert sleeps == [1, 2, 4]
