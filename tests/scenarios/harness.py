"""Glue between the scenario tests and the running system.

NEDEN ayrı dosya: the assertions in test_scenarios.py mirror the task text and must not change
when implementation details change. Everything that depends on *how* the system is wired
(bank URL, worker invocation, API keys) lives here and is filled in by WP10/WP11/WP16.
Until then every method raises NotImplementedError, so the scenarios start RED.
"""

from __future__ import annotations


class ScenarioHarness:
    def upload_and_publish(self, tenant: str, loan_type: str, credit: bytes, payment: bytes) -> int:
        """Upload a CSV pair to the simulated bank over HTTP and publish it. Returns version."""
        raise NotImplementedError("WP06 bank + WP16 harness wiring")

    def sync(self, tenant: str, loan_type: str) -> dict:
        """POST /api/sync with the tenant's own key, run the worker once, return the job JSON
        from GET /api/sync/{job_id}."""
        raise NotImplementedError("WP10 worker + sync endpoint")

    def get(self, as_tenant: str, path: str, **params):
        """GET an API path authenticated with `as_tenant`'s API key. Returns the response."""
        raise NotImplementedError("WP08 auth + WP11 read API")

    def post(self, as_tenant: str, path: str, payload: dict):
        raise NotImplementedError("WP08 auth + WP10 sync endpoint")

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
