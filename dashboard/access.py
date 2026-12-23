"""Who may see a dashboard page, and how the page gets its data.

NEDEN both live here: together they are the dashboard's whole tenant isolation. The tenant comes
from the logged-in user, and every read goes through the same API view an API key would use.
"""

from functools import wraps
from urllib.parse import urlencode

from django.contrib.auth.decorators import login_required
from django.core.exceptions import BadRequest, PermissionDenied
from django.http import Http404, HttpRequest, QueryDict
from django.views.decorators.cache import never_cache

from adapter.tenancy import LOAN_TYPES, TenantForbidden, resolve_tenant
from api.auth import Principal, tenant_of_user

# What a failed API answer means for a page; anything else is our own bug (500).
PAGE_ERRORS = {400: BadRequest, 403: PermissionDenied, 404: Http404}


def tenant_page(view):
    """Login, tenant and loan type for every page; calls view(request, tenant, loan_type)."""

    @wraps(view)
    @never_cache  # NEDEN: after logout the Back button must not show the bank's data again
    @login_required
    def wrapper(request, loan_type):
        tenant = tenant_of_user(request.user)
        if tenant is None:
            raise PermissionDenied("Kullanıcınız bir bankaya bağlı değil.")
        # NEDEN check a parameter that no page uses: same rule as in the API, a request for
        # another bank is refused and not silently answered with the user's own data.
        try:
            resolve_tenant(Principal(tenant, "session"), request.GET.get("tenant_id"))
        except TenantForbidden:
            raise PermissionDenied("Başka bir bankanın verisine erişemezsiniz.") from None
        if loan_type not in LOAN_TYPES:
            raise Http404
        return view(request, tenant, loan_type)

    return wrapper


def read_api(request, api_view, **params) -> dict:
    """Call one of our own GET API views inside this process and return its answer.

    NEDEN not our own ORM queries: tenant filter, parameter checks and paging exist once, in
    api/read_views.py. A page can never show something that the API would refuse.
    NEDEN a new request object: only what is listed in `params` reaches the API view.
    """
    call = HttpRequest()
    call.method = "GET"
    call.user = request.user
    call.GET = QueryDict(urlencode(params))
    response = api_view.as_view()(call)
    if response.status_code != 200:
        raise PAGE_ERRORS.get(response.status_code, RuntimeError)("API call failed")
    return response.data
