"""Tenant isolation helpers (plan §5.1 L2-L4, KARARLAR K22/K23). Read every `NEDEN`."""

from django.db import models

LOAN_TYPES = ("RETAIL", "COMMERCIAL")


class TenantForbidden(Exception):
    """The caller asked for a tenant that is not their own -> HTTP 403."""


class TenantContextMissing(Exception):
    """A query was built without naming a tenant -> programming error, never user error."""


class InvalidRequest(Exception):
    """The client sent a value we refuse (bad loan_type, ...) -> HTTP 400."""


def resolve_tenant(principal, requested_tenant_id) -> str:
    """Return the tenant the request may act on.

    NEDEN the tenant comes from the credential, never from the request: `tenant_id` in the
    query/body is user input. With tenant A's key, `tenant_id=<tenant B>` must not reach
    tenant B's data. The task's API has the parameter, so we keep it as a *check only*.

    NEDEN 403 (not 404, not silently ignored): tenant codes are public, so a clear error is
    more honest than "no data", and silently answering with the caller's own data would let
    a client believe it received another bank's data.

    NEDEN no database lookup of `requested_tenant_id`: an unknown tenant,
    so the response can never reveal which tenants exist.
    """
    if requested_tenant_id is None:
        return principal.tenant_id
    if requested_tenant_id != principal.tenant_id:
        raise TenantForbidden("tenant_id does not match the credential")
    return principal.tenant_id


def parse_loan_type(value) -> str:
    """Validate the `loan_type` parameter; anything else is a client error (400)."""
    if value not in LOAN_TYPES:
        raise InvalidRequest(f"loan_type must be one of {', '.join(LOAN_TYPES)}")
    return value


class TenantScopedManager(models.Manager):
    """The single door to tenant data (L3).

    NEDEN `get_queryset()` raises: with a normal manager, forgetting `.filter(tenant=...)`
    silently returns every bank's rows. Here forgetting is a loud error in the first test
    that touches the code, instead of a data leak in production.

    NEDEN `unscoped = models.Manager()` is declared next to this on each model: the worker
    (serves every tenant) and tests need it; the name makes each use visible in review
    (`grep unscoped`). API views must never use it.
    """

    def get_queryset(self):
        raise TenantContextMissing(
            f"{self.model.__name__}: use .for_tenant(tenant_id) (or .unscoped in worker/admin)"
        )

    def for_tenant(self, tenant_id: str) -> models.QuerySet:
        if not tenant_id:
            raise TenantContextMissing("for_tenant() needs a non-empty tenant id")
        # NEDEN a fresh QuerySet, not self.get_queryset(): that one raises on purpose.
        return models.QuerySet(self.model, using=self._db).filter(tenant_id=tenant_id)
