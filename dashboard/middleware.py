"""Decide about an upload before a single byte of it is stored."""

from django.conf import settings
from django.contrib.auth.views import redirect_to_login
from django.shortcuts import render


class UploadGuardMiddleware:
    """Only logged-in users may send files, and only up to MAX_UPLOAD_REQUEST_BYTES.

    NEDEN a middleware and not a check in the view: the CSRF check runs before the view and reads
    the form, which already writes the files to the temp folder. Without this class anybody could
    fill the disk without logging in.
    NEDEN Content-Length is enough: the server never reads more than that many bytes of a request.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        # NEDEN not /api/: the API accepts JSON only and answers 415 without reading the files.
        is_upload = request.content_type == "multipart/form-data"
        if is_upload and not request.path.startswith("/api/"):
            if not request.user.is_authenticated:
                return redirect_to_login("/")
            if int(request.META.get("CONTENT_LENGTH") or 0) > settings.MAX_UPLOAD_REQUEST_BYTES:
                return render(request, "413.html", status=413)
        return self.get_response(request)
