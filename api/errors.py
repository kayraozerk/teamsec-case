"""Error envelope + request id (plan §7: {"error": {"code", "message", "request_id"}})."""

import logging
import uuid

from django.core.exceptions import ObjectDoesNotExist, RequestDataTooBig, TooManyFieldsSent
from django.http import Http404
from rest_framework import exceptions
from rest_framework.response import Response

from adapter.tenancy import InvalidRequest, TenantForbidden


class RequestIdMiddleware:
    """NEDEN one uuid4 per request, also returned as `X-Request-ID`: a client that reports a
    problem can quote the id and the matching log line can be found."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        request.request_id = str(uuid.uuid4())
        response = self.get_response(request)
        response["X-Request-ID"] = request.request_id
        return response


logger = logging.getLogger(__name__)


def _classify(exc):
    """Map an exception to (http status, code, message); None = not ours, let DRF 500."""
    if isinstance(exc, exceptions.NotAuthenticated | exceptions.AuthenticationFailed):
        return 401, "UNAUTHENTICATED", "Authentication credentials missing or invalid."
    if isinstance(exc, TenantForbidden):
        return 403, "TENANT_FORBIDDEN", str(exc)
    if isinstance(exc, exceptions.PermissionDenied):
        # NEDEN ayrı kod: CSRF failure / user without tenant is not a cross-tenant attempt.
        return 403, "FORBIDDEN", str(exc.detail)
    if isinstance(exc, Http404 | ObjectDoesNotExist | exceptions.NotFound):
        return 404, "NOT_FOUND", "Not found."
    if isinstance(exc, InvalidRequest):
        return 400, "INVALID_REQUEST", str(exc)
    # NEDEN listed: Django raises these while parsing what the client sent; DRF does not
    # know them, so they would be a 500 (the first one even without a credential).
    if isinstance(exc, TooManyFieldsSent):
        return 400, "INVALID_REQUEST", "Too many query parameters or form fields."
    if isinstance(exc, RequestDataTooBig):
        return 413, "PAYLOAD_TOO_LARGE", "Request body is too large."
    if isinstance(exc, exceptions.APIException) and exc.status_code < 500:
        return exc.status_code, "INVALID_REQUEST", str(exc.detail)
    return None


def exception_handler(exc, context):
    classified = _classify(exc)
    if classified is None:
        # NEDEN: unexpected errors are 500 with the same envelope; details go to the log
        # (redacted), never to the client.
        logger.error("unhandled API error", exc_info=(type(exc), exc, exc.__traceback__))
        classified = (500, "INTERNAL", "Internal server error.")
    status, code, message = classified
    request_id = getattr(context["request"], "request_id", None) or str(uuid.uuid4())
    response = Response(
        {"error": {"code": code, "message": message, "request_id": request_id}}, status=status
    )
    if status == 401 and getattr(exc, "auth_header", None):
        response["WWW-Authenticate"] = exc.auth_header
    return response
