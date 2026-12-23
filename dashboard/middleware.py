"""Decide about files in a request before a single byte of them is stored."""

from django.conf import settings
from django.contrib.auth.views import redirect_to_login
from django.http import JsonResponse
from django.shortcuts import render

from dashboard.forms import MIB


class UploadGuardMiddleware:
    """Only logged-in users may send files, and only up to MAX_UPLOAD_REQUEST_BYTES.

    NEDEN a middleware and not a check in the view: the CSRF check runs before the view and reads
    the form, which already writes the files to the temp folder. Without this class anybody could
    fill the disk without logging in.
    NEDEN every address, also /api/: the CSRF check does this for each plain Django view, such as
    /api/health. The API takes JSON only, so there files are refused whoever sends them.
    NEDEN Content-Length is enough: the server never reads more than that many bytes of a request.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.content_type == "multipart/form-data":
            if request.path.startswith("/api/"):
                return _api_refusal(request)
            if not request.user.is_authenticated:
                return redirect_to_login("/")
            if int(request.META.get("CONTENT_LENGTH") or 0) > settings.MAX_UPLOAD_REQUEST_BYTES:
                limit = settings.MAX_UPLOAD_FILE_BYTES // MIB
                return render(request, "413.html", {"max_mib": limit}, status=413)
        return self.get_response(request)


def _api_refusal(request) -> JsonResponse:
    """The API's usual error body (api/errors.py), here before any API view runs."""
    error = {
        "code": "INVALID_REQUEST",
        "message": "The API accepts JSON only.",
        "request_id": request.request_id,
    }
    return JsonResponse({"error": error}, status=415)
