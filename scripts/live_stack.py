"""Talk to the running Docker stack from the host: HTTP for data, `docker compose exec` for setup.

Used by scripts/demo.py and scripts/scenarios.py. NEDEN standard library only, and nothing newer
than Python 3.9: whoever tries the project needs just Docker, make and the python3 of the system.
"""

from __future__ import annotations

import json
import secrets
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FINAL = ("SUCCEEDED", "REJECTED", "FAILED", "UNCHANGED")
SYNC_TIMEOUT_S = 180
# NEDEN no proxy: with HTTP_PROXY set, a request to localhost would otherwise leave the machine.
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class StackError(Exception):
    """Something outside the checked behaviour is wrong; the text is meant for the user."""


class SyncTimeout(StackError):
    """The worker did not finish a job in time."""


class Response:
    """The three things the scenario tests use of a response."""

    def __init__(self, status_code: int, content: bytes) -> None:
        self.status_code = status_code
        self.content = content

    def json(self):
        return json.loads(self.content)


def compose(*args: str) -> str:
    command = ["docker", "compose", *args]
    try:
        done = subprocess.run(command, cwd=ROOT, capture_output=True, text=True)  # noqa: S603
    except FileNotFoundError:
        raise StackError("docker komutu bulunamadı.") from None
    if done.returncode != 0:
        raise StackError(
            f"'{' '.join(command)}' başarısız oldu. Sistem çalışıyor mu? (make up)\n"
            f"{done.stderr.strip()}"
        )
    return done.stdout.strip()


def manage(*args: str) -> str:
    """Run a manage.py command in the web container, so with the limited database role."""
    return compose("exec", "-T", "web", "python", "manage.py", *args)


def http(method: str, url: str, headers: dict, body: bytes | None = None) -> Response:
    request = urllib.request.Request(url, body, headers, method=method)  # noqa: S310 - our URLs
    try:
        with OPENER.open(request, timeout=300) as answer:
            return Response(answer.status, answer.read())
    except urllib.error.HTTPError as exc:
        return Response(exc.code, exc.read())
    except OSError as exc:
        raise StackError(f"{url} cevap vermiyor: {exc}") from exc


class Stack:
    """The bank and the adapter's API, as seen from outside."""

    def __init__(self) -> None:
        # NEDEN ask Docker instead of reading .env: this is what is really running.
        self.web = "http://" + compose("port", "web", "8000")
        self.bank = "http://" + compose("port", "bank", "8001")
        pairs = compose("exec", "-T", "bank", "printenv", "BANK_KEYS").split(",")
        self.bank_keys = {t.strip(): key.strip() for t, _, key in (p.partition(":") for p in pairs)}
        self.api_keys: dict[str, str] = {}  # tenant -> key; filled by the caller

    # ---- the bank ----------------------------------------------------------------------
    def published_version(self, tenant: str, loan_type: str) -> int | None:
        url = f"{self.bank}/bank/{tenant}/{loan_type}/current/manifest"
        answer = http("GET", url, {"X-Bank-Key": self.bank_keys[tenant]})
        if answer.status_code == 404:
            return None
        return _expect(answer, 200)["version"]

    def upload(self, tenant: str, loan_type: str, credit: bytes, payment: bytes) -> int:
        """Upload a CSV pair and publish it; returns the bank's new version."""
        boundary = secrets.token_hex(16)
        body = b""
        for name, content in (("credit", credit), ("payment", payment)):
            body += (
                f"--{boundary}\r\nContent-Disposition: form-data; "
                f'name="{name}"; filename="{name}.csv"\r\nContent-Type: text/csv\r\n\r\n'
            ).encode()
            body += content + b"\r\n"
        body += f"--{boundary}--\r\n".encode()
        headers = {
            "X-Bank-Key": self.bank_keys[tenant],
            "Content-Type": f"multipart/form-data; boundary={boundary}",
        }
        url = f"{self.bank}/bank/{tenant}/{loan_type}/uploads?publish=true"
        return _expect(http("POST", url, headers, body), 201)["version"]

    # ---- the adapter -------------------------------------------------------------------
    def get(self, tenant: str, path: str, **params) -> Response:
        query = f"?{urllib.parse.urlencode(params)}" if params else ""
        return http("GET", self.web + path + query, {"X-API-Key": self.api_keys[tenant]})

    def post(self, tenant: str, path: str, payload: dict) -> Response:
        headers = {"X-API-Key": self.api_keys[tenant], "Content-Type": "application/json"}
        return http("POST", self.web + path, headers, json.dumps(payload).encode())

    def sync(self, tenant: str, loan_type: str, version: int) -> dict:
        """POST /api/sync, wait, and return the job that processed the bank's `version`.

        NEDEN not simply our own job: the worker also looks at the bank by itself every 30 s. If
        it was faster, our job is rightly UNCHANGED, and what happened to the version stands in
        the job before it. That job is looked up; UNCHANGED alone is never taken as a success.
        """
        answer = _expect(self.post(tenant, "/api/sync", {"loan_type": loan_type}), 202)
        job = self._wait(tenant, answer["status_url"])
        if job["status"] == "UNCHANGED":
            history = _expect(self.get(tenant, "/api/jobs", loan_type=loan_type), 200)["results"]
            for past in history:  # newest first
                if past["source_version"] == version and past["status"] != "UNCHANGED":
                    job = self._wait(tenant, f"/api/sync/{past['job_id']}")
                    break
        if job["status"] != "FAILED" and job["source_version"] != version:
            raise StackError(
                f"{tenant}/{loan_type}: sürüm {version} beklenirken iş {job['job_id']} "
                f"sürüm {job['source_version']} ile bitti."
            )
        return job

    def _wait(self, tenant: str, status_url: str) -> dict:
        deadline = time.monotonic() + SYNC_TIMEOUT_S
        while time.monotonic() < deadline:
            job = _expect(self.get(tenant, status_url), 200)
            if job["status"] in FINAL:
                return job
            time.sleep(0.3)
        raise SyncTimeout(
            f"Sync işi {SYNC_TIMEOUT_S} saniyede bitmedi. Worker çalışıyor mu? "
            "docker compose ps, docker compose logs worker"
        )


def _expect(answer: Response, status_code: int) -> dict:
    if answer.status_code != status_code:
        text = answer.content.decode("utf-8", "replace")[:300]
        raise StackError(f"HTTP {status_code} beklenirken {answer.status_code} geldi: {text}")
    return answer.json()
