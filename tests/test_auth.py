"""WP08: 401/403/404 contract, key storage, CSRF, log redaction (plan §5.1 L1-L4, L9)."""

import hmac
import logging
import sys
import uuid

import pytest
from django.contrib.auth import get_user_model
from django.middleware.csrf import _get_new_csrf_string
from django.test import override_settings
from rest_framework.test import APIClient

from adapter import keys
from adapter.keys import generate_api_key
from adapter.models import ApiKey, SyncJob, Tenant, UserTenant
from api.logfilters import RedactSecretsFilter

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("probe_urls"),
]


@pytest.fixture
def probe_urls():
    with override_settings(ROOT_URLCONF="tests.urls_auth_probe"):
        yield


def _key(tenant_id="BANK001"):
    return generate_api_key(Tenant.objects.get(pk=tenant_id), "test")


def _get(url, key=None, **kw):
    headers = {"HTTP_X_API_KEY": key} if key else {}
    return APIClient().get(url, **headers, **kw)


def _without_id(response):
    body = response.json()
    body["error"].pop("request_id")
    return body


def test_unauthenticated_401():
    for url in ("/echo", f"/job/{uuid.uuid4()}", "/loan?loan_type=RETAIL"):
        r = _get(url)
        assert r.status_code == 401, url
        assert r.json()["error"]["code"] == "UNAUTHENTICATED"
        assert r["WWW-Authenticate"] == "X-API-Key"


def test_invalid_api_key_returns_401():
    good = _key()
    for bad in (
        "garbage",
        "tsk_",
        good[:-1] + ("a" if good[-1] != "a" else "b"),
        good[:13] + "x" * 43,
    ):
        assert _get("/echo", bad).status_code == 401


def test_revoked_key_rejected():
    key = _key()
    assert _get("/echo", key).status_code == 200
    from django.utils import timezone

    ApiKey.objects.update(revoked_at=timezone.now())
    assert _get("/echo", key).status_code == 401


def test_tenant_from_key_when_param_absent():
    assert _get("/echo", _key("BANK002")).json() == {"tenant": "BANK002"}
    assert _get("/echo?tenant_id=BANK002", _key("BANK002")).status_code == 200


def test_cross_tenant_403():
    key = _key("BANK001")
    r = _get("/echo?tenant_id=BANK002", key)
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "TENANT_FORBIDDEN"
    r = APIClient().post("/echo", {"tenant_id": "BANK002"}, format="json", HTTP_X_API_KEY=key)
    assert r.status_code == 403
    # a clean query must not hide a foreign id in the body, and vice versa
    r = APIClient().post(
        "/echo?tenant_id=BANK001", {"tenant_id": "BANK003"}, format="json", HTTP_X_API_KEY=key
    )
    assert r.status_code == 403


def test_unknown_tenant_param_403_same_body_as_foreign():
    key = _key("BANK001")
    foreign = _get("/echo?tenant_id=BANK002", key)
    unknown = _get("/echo?tenant_id=BANK999", key)
    assert foreign.status_code == unknown.status_code == 403
    assert _without_id(foreign) == _without_id(unknown)
    assert "BANK002" not in foreign.content.decode()


def test_foreign_job_404():
    other = SyncJob.unscoped.create(
        tenant=Tenant.objects.get(pk="BANK002"), loan_type="RETAIL", trigger="MANUAL"
    )
    key = _key("BANK001")
    foreign = _get(f"/job/{other.id}", key)
    missing = _get(f"/job/{uuid.uuid4()}", key)
    assert foreign.status_code == missing.status_code == 404
    assert _without_id(foreign) == _without_id(missing)
    assert _get(f"/job/{other.id}", _key("BANK002")).status_code == 200


def test_invalid_loan_type_400():
    r = _get("/loan?loan_type=retail", _key())
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "INVALID_REQUEST"
    assert _get("/loan?loan_type=RETAIL", _key()).status_code == 200


def test_session_user_scoped_to_tenant():
    user = get_user_model().objects.create_user("dash", password="x")  # noqa: S106
    UserTenant.objects.create(user=user, tenant=Tenant.objects.get(pk="BANK003"))
    client = APIClient()
    client.force_login(user)
    assert client.get("/echo").json() == {"tenant": "BANK003"}
    assert client.get("/echo?tenant_id=BANK001").status_code == 403


def test_session_post_requires_csrf():
    user = get_user_model().objects.create_user("dash", password="x")  # noqa: S106
    UserTenant.objects.create(user=user, tenant=Tenant.objects.get(pk="BANK003"))
    client = APIClient(enforce_csrf_checks=True)
    client.force_login(user)
    assert client.post("/echo", {}, format="json").status_code == 403
    token = _get_new_csrf_string()
    client.cookies["csrftoken"] = token
    ok = client.post("/echo", {}, format="json", HTTP_X_CSRFTOKEN=token)
    assert ok.status_code == 200
    assert ok.json() == {"tenant": "BANK003"}


def test_session_user_without_tenant_403():
    user = get_user_model().objects.create_user("lonely", password="x")  # noqa: S106
    client = APIClient()
    client.force_login(user)
    assert client.get("/echo").status_code == 403


def test_error_envelope_has_request_id():
    r = _get("/echo")
    rid = r.json()["error"]["request_id"]
    assert uuid.UUID(rid)
    assert r["X-Request-ID"] == rid
    assert set(r.json()["error"]) == {"code", "message", "request_id"}
    assert _get("/echo", _key())["X-Request-ID"]  # also on success


def test_key_stored_hashed_not_plaintext():
    key = _key()
    row = ApiKey.objects.get()
    assert key.startswith("tsk_") and key[12] == "_" and row.prefix == key[4:12]
    assert row.key_hash != key
    assert len(row.key_hash) == 64
    assert key not in {row.prefix, row.key_hash, row.name}
    assert row.last_used_at is None
    assert keys.verify_api_key(key).pk == row.pk
    row.refresh_from_db()
    assert row.last_used_at is not None


def test_constant_time_compare_used(monkeypatch):
    calls = []
    real = hmac.compare_digest
    monkeypatch.setattr(
        keys.hmac, "compare_digest", lambda a, b: calls.append((a, b)) or real(a, b)
    )
    key = _key()
    assert keys.verify_api_key(key) is not None
    assert len(calls) == 1
    assert all(len(x) == 64 for x in calls[0])


def test_logs_redact_api_key(caplog):
    key = _key()
    log = logging.getLogger("redact-test")
    log.addFilter(RedactSecretsFilter())
    with caplog.at_level(logging.INFO, logger="redact-test"):
        log.info("got header X-API-Key: %s", key)
        log.info("headers=%s", {"X-Bank-Key": "bank-secret", "password": "hunter2"})
        log.info("token %s leaked", key)
    out = caplog.text
    for secret in (key, key[13:], "bank-secret", "hunter2"):
        assert secret not in out
    assert "***" in out


def test_traceback_is_redacted():
    import logging

    from api.logfilters import RedactSecretsFilter

    try:
        raise ValueError("bad key tsk_deadbeef_secretvalue")
    except ValueError:
        record = logging.LogRecord("x", logging.ERROR, __file__, 1, "boom", None, sys.exc_info())
    RedactSecretsFilter().filter(record)
    assert "secretvalue" not in (record.exc_text or "")


def test_nul_byte_key_is_401(client):
    from adapter.keys import verify_api_key

    assert verify_api_key("tsk_\x00\x00\x00\x00\x00\x00\x00\x00_abc") is None
