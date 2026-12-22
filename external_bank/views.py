import json

from django.conf import settings
from django.core.files.uploadedfile import UploadedFile
from django.http import FileResponse, JsonResponse
from django.http.multipartparser import MultiPartParserError
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET

from external_bank import storage as st
from external_bank.auth import bank_auth
from external_bank.errors import error_response
from external_bank.upload_handler import (
    LimitedTemporaryFileUploadHandler,
    UploadTooLarge,
    max_request_bytes,
)

CHUNK = 1024 * 1024


def get_storage() -> st.BankStorage:
    return st.BankStorage(settings.BANK_STORAGE)


@require_GET
def health(request):
    storage = settings.BANK_STORAGE
    return JsonResponse({"status": "ok", "service": "bank", "storage_exists": storage.exists()})


def _method_not_allowed():
    return error_response(405, "METHOD_NOT_ALLOWED", "Method not allowed.")


def _files_of(request) -> dict[str, UploadedFile]:
    # NEDEN set handlers here (before FILES is touched): works under any settings module and
    # guarantees the limit-counting handler is the only one.
    request.upload_handlers = [LimitedTemporaryFileUploadHandler(request)]
    return request.FILES


def _discard_temp_files(request) -> None:
    # NEDEN: UploadTooLarge is not Django's StopUpload, so Django never closes the temp files
    # of an aborted parse; without this a tenant could fill $TMPDIR with partial uploads.
    for handler in request.upload_handlers:
        if isinstance(handler, LimitedTemporaryFileUploadHandler):
            handler.cleanup()


def _chunks(uploaded: UploadedFile):
    return uploaded.chunks(CHUNK)


@csrf_exempt
@bank_auth
def uploads(request, tenant, loan_type):
    if request.method != "POST":
        return _method_not_allowed()
    try:
        declared = int(request.META.get("CONTENT_LENGTH") or 0)
    except ValueError:
        return error_response(400, "INVALID_CONTENT_LENGTH", "Content-Length must be an integer.")
    if declared > max_request_bytes():
        return error_response(413, "PAYLOAD_TOO_LARGE", "Request body exceeds the limit.")
    try:
        files = _files_of(request)
    except UploadTooLarge as exc:
        _discard_temp_files(request)
        return error_response(413, "PAYLOAD_TOO_LARGE", str(exc))
    except MultiPartParserError:
        _discard_temp_files(request)
        return error_response(400, "INVALID_MULTIPART", "Malformed multipart body.")
    missing = [n for n in st.FILE_NAMES if n not in files]
    if missing:
        return error_response(400, "MISSING_FILE", f"Missing file field(s): {', '.join(missing)}.")
    storage = get_storage()
    try:
        result = storage.create_upload(
            tenant, loan_type, {name: _chunks(files[name]) for name in st.FILE_NAMES}
        )
    except st.InvalidCsv as exc:
        return error_response(400, "INVALID_CSV", str(exc))
    body = {
        "upload_id": result["upload_id"],
        "credit_rows": result["credit"]["rows"],
        "payment_rows": result["payment"]["rows"],
        "credit_sha256": result["credit"]["sha256"],
        "payment_sha256": result["payment"]["sha256"],
        "credit_bytes": result["credit"]["bytes"],
        "payment_bytes": result["payment"]["bytes"],
    }
    if request.GET.get("publish", "").lower() == "true":
        manifest = storage.publish(tenant, loan_type, result["upload_id"])
        body |= {"version": manifest["version"], "published_at": manifest["published_at"]}
    return JsonResponse(body, status=201)


def _publish(request, tenant, loan_type):
    try:
        upload_id = json.loads(request.body or b"{}").get("upload_id")
    except (ValueError, AttributeError):
        return error_response(400, "INVALID_JSON", 'Body must be JSON {"upload_id": "..."}.')
    if not isinstance(upload_id, str):
        return error_response(400, "INVALID_JSON", "upload_id is required.")
    try:
        manifest = get_storage().publish(tenant, loan_type, upload_id)
    except st.UploadNotFound:
        return error_response(404, "UPLOAD_NOT_FOUND", "Unknown upload_id.")
    return JsonResponse(
        {
            "version": manifest["version"],
            "published_at": manifest["published_at"],
            "files": manifest["files"],
        }
    )


def _page(request, tenant, loan_type):
    storage = get_storage()
    name = request.GET.get("file", "")
    if name not in st.FILE_NAMES:
        return error_response(400, "INVALID_FILE", "file must be credit or payment.")
    try:
        limit = int(request.GET.get("limit", 500))
        version = int(request.GET["version"]) if request.GET.get("version") else None
    except ValueError:
        return error_response(400, "INVALID_PARAMETER", "limit and version must be integers.")
    if limit < 1:
        return error_response(400, "INVALID_PARAMETER", "limit must be >= 1.")
    if version is None:
        manifest = storage.read_manifest(tenant, loan_type)
        if manifest is None:
            return error_response(404, "NO_SNAPSHOT", "Nothing has been published yet.")
        version = manifest["version"]
    try:
        path = storage.file_path(tenant, loan_type, version, name)
        rows, next_cursor = storage.read_page(path, request.GET.get("cursor"), limit)
    except (st.VersionGone, FileNotFoundError):
        # NEDEN FileNotFoundError: the version can be pruned between path resolution and open.
        return error_response(404, "VERSION_GONE", f"Version {version} is not available.")
    except st.InvalidCursor as exc:
        return error_response(400, "INVALID_CURSOR", str(exc))
    return JsonResponse(
        {"version": version, "file": name, "rows": rows, "next_cursor": next_cursor}
    )


@csrf_exempt
@bank_auth
def current(request, tenant, loan_type):
    if request.method == "PUT":
        return _publish(request, tenant, loan_type)
    if request.method == "GET":
        return _page(request, tenant, loan_type)
    return _method_not_allowed()


@require_GET
@bank_auth
def manifest(request, tenant, loan_type):
    data = get_storage().read_manifest(tenant, loan_type)
    if data is None:
        return error_response(404, "NO_SNAPSHOT", "Nothing has been published yet.")
    return JsonResponse(data)


@require_GET
@bank_auth
def snapshot(request, tenant, loan_type, version, filename):
    name = filename.removesuffix(".csv")
    if name == filename:
        return error_response(404, "NOT_FOUND", "Unknown file.")
    try:
        path = get_storage().file_path(tenant, loan_type, version, name)
    except st.VersionGone:
        return error_response(404, "VERSION_GONE", f"Version {version} is not available.")
    try:
        handle = open(path, "rb")  # noqa: SIM115 - closed by FileResponse
    except FileNotFoundError:  # pruned between path resolution and open
        return error_response(404, "VERSION_GONE", f"Version {version} is not available.")
    return FileResponse(handle, content_type="text/csv")
