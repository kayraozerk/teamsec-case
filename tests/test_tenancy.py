"""WP08: tenant resolution + the single-door manager (plan §5.1 L2-L4)."""

import pytest

from adapter.models import SyncJob, Tenant
from adapter.tenancy import (
    InvalidRequest,
    TenantContextMissing,
    TenantForbidden,
    parse_loan_type,
    resolve_tenant,
)
from api.auth import Principal

pytestmark = pytest.mark.django_db


def _job(tenant_id, loan_type="RETAIL"):
    return SyncJob.unscoped.create(
        tenant=Tenant.objects.get(pk=tenant_id), loan_type=loan_type, trigger="MANUAL"
    )


def test_manager_without_context_raises():
    with pytest.raises(TenantContextMissing):
        SyncJob.objects.all()
    with pytest.raises(TenantContextMissing):
        SyncJob.objects.count()
    with pytest.raises(TenantContextMissing):
        SyncJob.objects.for_tenant("")


def test_for_tenant_filters():
    mine, other = _job("BANK001"), _job("BANK002")
    assert list(SyncJob.objects.for_tenant("BANK001")) == [mine]
    assert SyncJob.objects.for_tenant("BANK001").filter(pk=other.pk).count() == 0
    assert SyncJob.unscoped.count() == 2


def test_resolve_tenant_rules():
    p = Principal(tenant_id="BANK001", kind="api_key")
    assert resolve_tenant(p, None) == "BANK001"
    assert resolve_tenant(p, "BANK001") == "BANK001"
    for bad in ("BANK002", "BANK999", "", 1):
        with pytest.raises(TenantForbidden):
            resolve_tenant(p, bad)


def test_parse_loan_type():
    assert parse_loan_type("RETAIL") == "RETAIL"
    assert parse_loan_type("COMMERCIAL") == "COMMERCIAL"
    for bad in ("retail", "", None, "X"):
        with pytest.raises(InvalidRequest):
            parse_loan_type(bad)
