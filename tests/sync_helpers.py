"""A bank for the sync tests: the real one over HTTP, or a fake one that misbehaves on purpose."""

from __future__ import annotations

import hashlib
import threading
from contextlib import contextmanager
from socketserver import ThreadingMixIn
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer, make_server

import httpx
import psycopg
from django.core.handlers.wsgi import WSGIHandler
from django.db import connection
from django.test import override_settings

from adapter.bank_client import BankClient
from adapter.job_queue import claim_next_job, open_job
from adapter.sync import run_job
from tests.scenarios.factory import build_snapshot, make_invalid

KEYS = {"BANK001": "k-one", "BANK002": "k-two", "BANK003": "k-three"}
VALID = build_snapshot("RETAIL", 3)
VALID_2 = build_snapshot("RETAIL", 5, id_prefix="NEW_")
INVALID = make_invalid(build_snapshot("RETAIL", 3, id_prefix="BAD_"))


class _Server(ThreadingMixIn, WSGIServer):
    daemon_threads = True


class _Quiet(WSGIRequestHandler):
    def log_message(self, *args):
        pass


class _BankHandler(WSGIHandler):
    """NEDEN urlconf per request: ROOT_URLCONF stays the adapter's, so one test can talk to the
    API and to the bank at the same time."""

    def get_response(self, request):
        request.urlconf = "config.urls_bank"
        return super().get_response(request)


@contextmanager
def running_bank(storage):
    """The simulated bank on a free port; settings point the adapter at it."""
    with override_settings(MIDDLEWARE=[]):  # only while the handler reads the setting
        handler = _BankHandler()
    server = make_server("127.0.0.1", 0, handler, _Server, _Quiet)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_port}"
    try:
        with override_settings(BANK_BASE_URL=url, BANK_KEYS=KEYS, BANK_STORAGE=storage):
            yield url
    finally:
        server.shutdown()
        server.server_close()


def upload(url: str, snapshot, tenant: str = "BANK001", loan_type: str = "RETAIL") -> int:
    """Upload and publish at the bank; returns the new version."""
    response = httpx.post(
        f"{url}/bank/{tenant}/{loan_type}/uploads?publish=true",
        files={
            "credit": ("credit.csv", snapshot.credit),
            "payment": ("payment.csv", snapshot.payment),
        },
        headers={"X-Bank-Key": KEYS[tenant]},
    )
    assert response.status_code == 201, response.text
    return response.json()["version"]


def fake_bank(handler) -> BankClient:
    """A bank client whose answers come from `handler(request)`; its retries do not sleep."""
    return BankClient(
        "http://bank.test", KEYS, sleep=lambda s: None, transport=httpx.MockTransport(handler)
    )


def snapshot_handler(snapshot, version: int, csv_response=None, calls: list | None = None):
    """Handler for fake_bank(): a correct manifest; `csv_response(content)` may break the CSVs."""
    content = {"credit": snapshot.credit, "payment": snapshot.payment}
    files = {
        name: {"rows": 1, "bytes": len(body), "sha256": hashlib.sha256(body).hexdigest()}
        for name, body in content.items()
    }

    def handler(request):
        if calls is not None:
            calls.append(request.url.path)
        if request.url.path.endswith("/manifest"):
            return httpx.Response(200, json={"version": version, "files": files})
        body = content[request.url.path.rsplit("/", 1)[1].removesuffix(".csv")]
        return csv_response(body) if csv_response else httpx.Response(200, content=body)

    return handler


def run_new_job(bank: BankClient, trigger: str = "MANUAL", slot=("BANK001", "RETAIL")):
    """Queue, claim and run one job; returns the finished row."""
    assert open_job(*slot, trigger) is not None
    job = claim_next_job()
    run_job(job, bank)
    job.refresh_from_db()
    return job


def second_connection(**options) -> psycopg.Connection:
    """NEDEN not Django's connection: locks only matter between two connections."""
    params = connection.get_connection_params()
    keys = ("host", "port", "dbname", "user", "password")
    return psycopg.connect(**{k: params[k] for k in keys if k in params}, **options)
