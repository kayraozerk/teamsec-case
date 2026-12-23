"""Authentication, permission and tenant extraction for the API (plan §5.1 L1/L2, K21/K22).

Status codes, in one place:
  401  no/invalid credential          -> ApiKeyAuthentication / HasTenant (NotAuthenticated)
  403  valid credential, foreign tenant parameter, or CSRF failure -> tenant_from_request
  404  object of another tenant       -> `for_tenant(t).get(...)` in the view (DoesNotExist)
"""

from dataclasses import dataclass

from rest_framework import exceptions
from rest_framework.authentication import BaseAuthentication, SessionAuthentication
from rest_framework.permissions import BasePermission

from adapter.keys import verify_api_key
from adapter.models import UserTenant
from adapter.tenancy import resolve_tenant

API_KEY_HEADER = "HTTP_X_API_KEY"  # Django's META name for the `X-API-Key` header


@dataclass(frozen=True)
class Principal:
    """Who is calling and for which tenant. `request.user` is this object, not a Django user.

    NEDEN our own small object: an API key has no User row; the only facts the rest of the
    code may rely on are the tenant and how it was proven.
    """

    tenant_id: str
    kind: str  # "api_key" | "session"
    key_id: int | None = None
    is_authenticated = True  # class attribute (not a field): DRF/Django read it


class ApiKeyAuthentication(BaseAuthentication):
    def authenticate(self, request):
        raw = request.META.get(API_KEY_HEADER)
        if raw is None:
            return None  # NEDEN None, not an error: let the next class (session) try.
        row = verify_api_key(raw)
        if row is None:
            # NEDEN same error for unknown / malformed / revoked / wrong secret: the client
            # learns nothing about which part failed.
            raise exceptions.AuthenticationFailed("Invalid API key.")
        return Principal(tenant_id=row.tenant_id, kind="api_key", key_id=row.pk), row

    def authenticate_header(self, request):
        # NEDEN this method exists at all: DRF answers an unauthenticated request with 401
        # only if the FIRST authentication class returns a header here; otherwise it silently
        # downgrades to 403 (the classic mistake). Keep this class first in settings.
        return "X-API-Key"


def tenant_of_user(user) -> str | None:
    """The bank a dashboard user works for; None if nobody linked the user to one."""
    return UserTenant.objects.filter(user=user).values_list("tenant_id", flat=True).first()


class TenantSessionAuthentication(SessionAuthentication):
    """Dashboard login. NEDEN subclass of SessionAuthentication: it already enforces CSRF
    for unsafe methods (POST...), which cookie-based auth requires."""

    def authenticate(self, request):
        result = super().authenticate(request)  # also runs the CSRF check
        if result is None:
            return None
        user, _ = result
        tenant_id = tenant_of_user(user)
        if tenant_id is None:
            # NEDEN 403 not 401: the person IS authenticated, but belongs to no tenant.
            raise exceptions.PermissionDenied("User is not linked to a tenant.")
        return Principal(tenant_id=tenant_id, kind="session"), None


class HasTenant(BasePermission):
    """NEDEN a permission instead of per-view checks: a new endpoint is protected by default
    (settings.DEFAULT_PERMISSION_CLASSES) and must opt OUT explicitly (AllowAny)."""

    def has_permission(self, request, view):
        # With no credential request.user is None -> False -> DRF raises NotAuthenticated
        # (401, thanks to authenticate_header above), not PermissionDenied.
        return isinstance(request.user, Principal)


def tenant_from_request(request) -> str:
    """The tenant for this request, from the credential; query/body `tenant_id` only checked.

    NEDEN both places are checked: a client could put the foreign id in the JSON body while
    the query is clean (or the other way round); either mismatch is a 403.
    """
    principal = request.user
    resolved = principal.tenant_id
    body = request.data if isinstance(request.data, dict) else {}
    for requested in (request.query_params.get("tenant_id"), body.get("tenant_id")):
        resolved = resolve_tenant(principal, requested)
    return resolved
