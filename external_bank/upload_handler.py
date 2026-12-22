"""Upload handler that enforces size limits while the body streams in.

NEDEN: DATA_UPLOAD_MAX_MEMORY_SIZE does not cover file parts, so without this a client could
fill the disk. Counting happens in receive_data_chunk, i.e. before more bytes are written.
"""

from django.conf import settings
from django.core.files.uploadhandler import TemporaryFileUploadHandler

DEFAULT_MAX_FILE_BYTES = 268_435_456  # 256 MiB, plan §3.7
DEFAULT_MAX_REQUEST_BYTES = 545_259_520  # 520 MiB


class UploadTooLarge(Exception):  # noqa: N818 - domain exception, not an "Error"
    def __init__(self, what: str, limit: int):
        super().__init__(f"{what} exceeds the limit of {limit} bytes")


def max_file_bytes() -> int:
    return int(getattr(settings, "MAX_UPLOAD_FILE_BYTES", DEFAULT_MAX_FILE_BYTES))


def max_request_bytes() -> int:
    return int(getattr(settings, "MAX_UPLOAD_REQUEST_BYTES", DEFAULT_MAX_REQUEST_BYTES))


class LimitedTemporaryFileUploadHandler(TemporaryFileUploadHandler):
    """Always streams to a temp file on disk and aborts when a limit is crossed."""

    def __init__(self, request=None):
        super().__init__(request)
        self.file_limit = max_file_bytes()
        self.request_limit = max_request_bytes()
        self.file_bytes = 0
        self.request_bytes = 0
        self.created = []

    def cleanup(self):
        """Close (= delete) every temp file this handler created, finished or partial."""
        for uploaded in self.created:
            try:
                uploaded.close()
            except OSError:
                pass
        self.created.clear()

    def new_file(self, *args, **kwargs):
        self.file_bytes = 0
        super().new_file(*args, **kwargs)
        self.created.append(self.file)

    def receive_data_chunk(self, raw_data, start):
        self.file_bytes += len(raw_data)
        self.request_bytes += len(raw_data)
        if self.file_bytes > self.file_limit:
            raise UploadTooLarge("file", self.file_limit)
        if self.request_bytes > self.request_limit:
            raise UploadTooLarge("request", self.request_limit)
        return super().receive_data_chunk(raw_data, start)
