"""WP06 simulated bank: no database, offline. Settings are overridden per test so the suite
runs under the default pytest settings module (config.settings)."""

import io
import json

import pytest
from django.test import Client, override_settings

from external_bank.storage import BankStorage

KEYS = {"BANK001": "k-one", "BANK002": "k-two"}
CREDIT = b"loan_no;amount\r\nL1;100,50\r\nL2;200\r\nL3;300"  # no final newline on purpose
PAYMENT = b"loan_no;seq;due\r\nL1;1;2024-01-01\r\nL1;2;2024-02-01\r\nL2;1;2024-01-05\r\n"
H1 = {"HTTP_X_BANK_KEY": "k-one"}
H2 = {"HTTP_X_BANK_KEY": "k-two"}
BASE = "/bank/BANK001/RETAIL"


@pytest.fixture
def bank(tmp_path):
    with override_settings(
        ROOT_URLCONF="config.urls_bank",
        BANK_STORAGE=tmp_path,
        BANK_KEYS=KEYS,
        APPEND_SLASH=False,
        ALLOWED_HOSTS=["*"],
        MIDDLEWARE=[],
    ):
        yield Client()


def _upload(client, credit=CREDIT, payment=PAYMENT, query="", headers=H1, base=BASE):
    data = {"credit": io.BytesIO(credit), "payment": io.BytesIO(payment)}
    data["credit"].name, data["payment"].name = "credit.csv", "payment.csv"
    return client.post(f"{base}/uploads{query}", data, **headers)


def _publish(client, upload_id, base=BASE):
    return client.put(
        f"{base}/current",
        json.dumps({"upload_id": upload_id}),
        content_type="application/json",
        **H1,
    )


def test_upload_csv_pair(bank):
    response = _upload(bank)
    assert response.status_code == 201
    body = response.json()
    assert body["credit_rows"] == 3  # final line without newline counts
    assert body["payment_rows"] == 3  # CRLF handled
    assert body["credit_bytes"] == len(CREDIT) and len(body["payment_sha256"]) == 64
    assert "version" not in body
    # Structural checks only.
    assert _upload(bank, credit=b"").status_code == 400
    assert _upload(bank, credit=b"no delimiter\r\nx\r\n").status_code == 400


def test_publish_bumps_version(bank):
    first = _publish(bank, _upload(bank).json()["upload_id"])
    second = _publish(bank, _upload(bank).json()["upload_id"])
    assert (first.status_code, first.json()["version"]) == (200, 1)
    assert second.json()["version"] == 2
    assert second.json()["files"]["credit"]["rows"] == 3
    assert _publish(bank, "0" * 32).status_code == 404
    assert _publish(bank, "../etc").status_code == 404
    assert _publish(bank, _upload(bank).json()["upload_id"]).json()["version"] == 3
    manifest = bank.get(f"{BASE}/current/manifest", **H1).json()
    assert manifest["version"] == 3 and manifest["tenant"] == "BANK001"


def test_upload_publish_shortcut(bank):
    body = _upload(bank, query="?publish=true").json()
    assert body["version"] == 1 and body["published_at"]
    assert bank.get(f"{BASE}/current/manifest", **H1).json()["version"] == 1


def test_no_snapshot_404(bank):
    response = bank.get(f"{BASE}/current/manifest", **H1)
    assert response.status_code == 404 and response.json()["error"]["code"] == "NO_SNAPSHOT"


def _pages(client, version=None, limit=2):
    rows, cursor, seen_version = [], None, None
    while True:
        query = f"file=payment&limit={limit}"
        query += f"&version={version}" if version else ""
        query += f"&cursor={cursor}" if cursor else ""
        body = client.get(f"{BASE}/current?{query}", **H1).json()
        rows += body["rows"]
        seen_version = body["version"]
        cursor = body["next_cursor"]
        if cursor is None:
            return rows, seen_version


def test_current_json_paginated_version_pinned(bank):
    _upload(bank, query="?publish=true")
    rows, version = _pages(bank)
    assert version == 1 and len(rows) == 3  # == upload rows, 2 pages
    assert all(isinstance(v, str) for r in rows for v in r.values())
    assert rows[0] == {"loan_no": "L1", "seq": "1", "due": "2024-01-01"}
    # A newer publish must not change what version=1 returns.
    _upload(bank, payment=PAYMENT + b"L9;1;2025-01-01\r\n", query="?publish=true")
    pinned, v = _pages(bank, version=1)
    assert v == 1 and pinned == rows
    latest, v = _pages(bank)
    assert v == 2 and len(latest) == 4
    # Errors
    assert bank.get(f"{BASE}/current?file=payment&cursor=!!", **H1).status_code == 400
    assert bank.get(f"{BASE}/current?file=bogus", **H1).status_code == 400
    gone = bank.get(f"{BASE}/current?file=payment&version=99", **H1)
    assert gone.status_code == 404 and gone.json()["error"]["code"] == "VERSION_GONE"


def test_persist_across_restart(bank, tmp_path):
    _upload(bank, query="?publish=true")
    fresh = BankStorage(tmp_path)  # a "restarted" process only has the disk
    manifest = fresh.read_manifest("BANK001", "RETAIL")
    assert manifest["version"] == 1 and manifest["files"]["payment"]["rows"] == 3
    upload_id = _upload(bank).json()["upload_id"]
    assert fresh.publish("BANK001", "RETAIL", upload_id)["version"] == 2


def test_bank_key_scoped_to_tenant(bank):
    response = bank.get("/bank/BANK002/RETAIL/current/manifest", **H1)
    assert response.status_code == 403
    assert bank.get("/bank/BANK002/RETAIL/current/manifest", **H2).status_code == 404
    assert _upload(bank, headers=H2).status_code == 403  # path is BANK001
    assert bank.get("/bank/NOPE/RETAIL/current/manifest", **H1).status_code == 403


def test_missing_key_401(bank):
    assert bank.get(f"{BASE}/current/manifest").status_code == 401
    wrong = bank.get(f"{BASE}/current/manifest", HTTP_X_BANK_KEY="nope")
    assert wrong.status_code == 401 and wrong.json()["error"]["code"] == "UNAUTHENTICATED"
    assert bank.get("/bank/health").status_code == 200


def test_snapshot_csv_streams(bank):
    _upload(bank, query="?publish=true")
    response = bank.get(f"{BASE}/snapshots/1/credit.csv", **H1)
    assert response.status_code == 200 and response.streaming
    assert response["Content-Type"].startswith("text/csv")
    assert b"".join(response.streaming_content) == CREDIT
    assert bank.get(f"{BASE}/snapshots/7/credit.csv", **H1).status_code == 404
    assert bank.get(f"{BASE}/snapshots/1/other.csv", **H1).status_code == 404


def test_over_limit_413(bank, settings):
    settings.MAX_UPLOAD_FILE_BYTES = 1024
    response = _upload(bank, credit=b"a;b\r\n" + b"x;y\r\n" * 400)
    assert response.status_code == 413 and response.json()["error"]["code"] == "PAYLOAD_TOO_LARGE"
    settings.MAX_UPLOAD_FILE_BYTES = 10_000
    settings.MAX_UPLOAD_REQUEST_BYTES = 1500
    big = b"a;b\r\n" + b"x;y\r\n" * 150
    assert _upload(bank, credit=big, payment=big).status_code == 413  # total cap
    settings.MAX_UPLOAD_REQUEST_BYTES = 200
    assert _upload(bank).status_code == 413  # Content-Length pre-check
    settings.MAX_UPLOAD_REQUEST_BYTES = 10_000
    assert _upload(bank).status_code == 201


def test_keeps_last_three_versions(bank, tmp_path):
    for _ in range(5):
        _upload(bank, query="?publish=true")
    kept = sorted(int(p.name) for p in (tmp_path / "BANK001/RETAIL/versions").iterdir())
    assert kept == [3, 4, 5]
    assert bank.get(f"{BASE}/snapshots/2/credit.csv", **H1).status_code == 404
    assert bank.get(f"{BASE}/current?file=credit&version=1", **H1).status_code == 404


def test_invalid_loan_type_400(bank):
    response = bank.get("/bank/BANK001/PERSONAL/current/manifest", **H1)
    assert response.status_code == 400 and response.json()["error"]["code"] == "INVALID_LOAN_TYPE"
    assert _upload(bank, base="/bank/BANK001/retail").status_code == 400


def test_413_leaves_no_temp_files(bank, settings, tmp_path):
    tmp = tmp_path / "uploadtmp"
    tmp.mkdir()
    settings.FILE_UPLOAD_TEMP_DIR = str(tmp)
    settings.MAX_UPLOAD_FILE_BYTES = 1024
    # payment (second part) is the oversized one, so credit is already a completed temp file.
    big = b"a;b\r\n" + b"x;y\r\n" * 400
    assert _upload(bank, payment=big).status_code == 413
    assert list(tmp.iterdir()) == []


def test_non_numeric_content_length_400(bank):
    response = bank.post(f"{BASE}/uploads", CONTENT_LENGTH="abc", **H1)
    assert response.status_code == 400


def test_version_pruned_between_resolve_and_open_404(bank, monkeypatch):
    _upload(bank, query="?publish=true")
    from external_bank import storage as st

    real = st.BankStorage.file_path

    def vanishing(self, *args):
        path = real(self, *args)
        path.unlink()
        return path

    monkeypatch.setattr(st.BankStorage, "file_path", vanishing)
    page = bank.get(f"{BASE}/current?file=credit", **H1)
    assert page.status_code == 404 and page.json()["error"]["code"] == "VERSION_GONE"
    _upload(bank, query="?publish=true")
    csv_ = bank.get(f"{BASE}/snapshots/2/credit.csv", **H1)
    assert csv_.status_code == 404 and csv_.json()["error"]["code"] == "VERSION_GONE"


def test_mid_line_cursor_rejected(bank):
    from external_bank.storage import encode_cursor

    _upload(bank, query="?publish=true")
    header_end = len(b"loan_no;seq;due\r\n")
    ok = bank.get(f"{BASE}/current?file=payment&cursor={encode_cursor(header_end)}", **H1)
    assert ok.status_code == 200
    mid = bank.get(f"{BASE}/current?file=payment&cursor={encode_cursor(header_end + 3)}", **H1)
    assert mid.status_code == 400 and mid.json()["error"]["code"] == "INVALID_CURSOR"


def test_row_counts_skip_blank_lines(bank):
    credit = b"loan_no;amount\r\n\r\nL1;1\r\n\r\n\r\nL2;2\r\n\r\n"
    body = _upload(bank, credit=credit, query="?publish=true").json()
    assert body["credit_rows"] == 2
    rows = bank.get(f"{BASE}/current?file=credit", **H1).json()["rows"]
    assert len(rows) == body["credit_rows"]
