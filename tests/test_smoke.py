"""WP01 smoke tests: the skeleton boots, talks to PostgreSQL, health is public."""

import pytest
from django.db import connection

pytestmark = pytest.mark.django_db


def test_health_ok(client):
    response = client.get("/api/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "service": "web", "db": "postgresql"}


def test_db_vendor_postgres():
    # NEDEN: plan G-03 — tests must run on real PostgreSQL, never SQLite, because the
    # warehouse relies on COPY, composite keys, STDDEV_POP and transactional DDL.
    assert connection.vendor == "postgresql"


def test_health_has_no_trailing_slash_redirect(client):
    # APPEND_SLASH=False: the slash variant must 404, not 301.
    assert client.get("/api/health/").status_code == 404
