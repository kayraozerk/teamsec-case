"""Glue between the scenario tests and the running system.

NEDEN ayrı dosya: the assertions in test_scenarios.py mirror the task text and must not change
when implementation details change. Everything that depends on *how* the system is wired
(bank URL, worker invocation, API keys) lives here.

The chain is the real one: the CSVs go to the simulated bank over HTTP, the worker command
downloads them, runs the Rust program and writes to PostgreSQL, and the answers come from the API.
"""

from __future__ import annotations

from unittest.mock import patch

from django.core.management import call_command
from rest_framework.test import APIClient

from adapter.keys import generate_api_key
from adapter.management.commands.sync_worker import Command
from adapter.models import Tenant
from tests.scenarios.factory import Snapshot
from tests.sync_helpers import upload


class ScenarioHarness:
    def __init__(self, bank_url: str) -> None:
        self._bank_url = bank_url
        self._clients: dict[str, APIClient] = {}

    def upload_and_publish(self, tenant: str, loan_type: str, credit: bytes, payment: bytes) -> int:
        """Upload a CSV pair to the simulated bank over HTTP and publish it. Returns version."""
        return upload(self._bank_url, Snapshot(credit, payment, ()), tenant, loan_type)

    def sync(self, tenant: str, loan_type: str) -> dict:
        """POST /api/sync with the tenant's own key, run the worker once, return the job JSON
        from GET /api/sync/{job_id}."""
        response = self.post(tenant, "/api/sync", {"loan_type": loan_type})
        assert response.status_code == 202, response.content
        # NEDEN no scan here: a scan looks at every slot, so it would load a second upload of the
        # test by itself, and the sync asked for next would rightly answer UNCHANGED. This is the
        # worker between two scans: it only runs what was asked for. test_worker.py covers scans.
        with patch.object(Command, "scan_all"):
            call_command("sync_worker", "--once")
        return self.get(tenant, response.json()["status_url"]).json()

    def get(self, as_tenant: str, path: str, **params):
        """GET an API path authenticated with `as_tenant`'s API key. Returns the response."""
        return self._client(as_tenant).get(path, params)

    def post(self, as_tenant: str, path: str, payload: dict):
        return self._client(as_tenant).post(path, payload, format="json")

    def _client(self, tenant: str) -> APIClient:
        if tenant not in self._clients:
            client = APIClient()
            key = generate_api_key(Tenant.objects.get(pk=tenant), "scenario")
            client.credentials(HTTP_X_API_KEY=key)
            self._clients[tenant] = client
        return self._clients[tenant]

    def all_rows(self, as_tenant: str, loan_type: str, resource: str = "loans") -> list[dict]:
        """Follow /api/data pagination and return every row."""
        rows, page = [], 1
        while True:
            body = self.get(
                as_tenant,
                "/api/data",
                tenant_id=as_tenant,
                loan_type=loan_type,
                resource=resource,
                page=page,
                page_size=200,
            ).json()
            rows.extend(body["results"])
            if not body.get("next"):
                return rows
            page += 1
