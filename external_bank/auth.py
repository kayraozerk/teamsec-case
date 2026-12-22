"""Per-tenant `X-Bank-Key` authentication (plan §5.1 L8).

NEDEN: tenants are data, not code — the tenant list is whatever `settings.BANK_KEYS`
(a {tenant: key} dict parsed from the BANK_KEYS env var) contains. The tenant is derived from
the *key*, then compared with the path: a valid key for another tenant is 403, never a
silent switch. Key values are never logged or echoed.
"""

import hmac
from functools import wraps

from django.conf import settings

from external_bank.errors import error_response

LOAN_TYPES = ("RETAIL", "COMMERCIAL")


def tenant_for_key(presented: str) -> str | None:
    """Return the tenant owning `presented`, comparing against every key in constant time."""
    matched = None
    for tenant, key in settings.BANK_KEYS.items():
        # NEDEN no early exit: response time must not reveal which key prefix matched.
        if hmac.compare_digest(presented.encode(), key.encode()):
            matched = tenant
    return matched


def bank_auth(view):
    """Authenticate, enforce tenant scope (403) and validate loan_type (400)."""

    @wraps(view)
    def wrapper(request, tenant, loan_type, *args, **kwargs):
        presented = request.headers.get("X-Bank-Key", "")
        key_tenant = tenant_for_key(presented) if presented else None
        if key_tenant is None:
            return error_response(401, "UNAUTHENTICATED", "Missing or unknown X-Bank-Key.")
        if key_tenant != tenant:
            return error_response(403, "FORBIDDEN_TENANT", "Key is not valid for this tenant.")
        if loan_type not in LOAN_TYPES:
            return error_response(
                400, "INVALID_LOAN_TYPE", "loan_type must be RETAIL or COMMERCIAL."
            )
        return view(request, tenant, loan_type, *args, **kwargs)

    return wrapper
