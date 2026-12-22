"""Log redaction (plan §5.1 L9): secrets must never reach a log line."""

import logging
import re

# `tsk_...` API keys anywhere in the text.
_KEY = re.compile(r"tsk_[A-Za-z0-9_\-]+")
# `X-API-Key: abc`, `'x-bank-key': 'abc'`, `password=abc`, `"password": "abc"` ...
_FIELD = re.compile(
    r"""(?ix)(x-api-key|x-bank-key|http_x_api_key|http_x_bank_key|password|authorization|sessionid|csrftoken|cookie)
        (["']?\s*[:=]\s*["']?)([^\s"',}]+)"""
)


def redact(text: str) -> str:
    text = _FIELD.sub(lambda m: f"{m.group(1)}{m.group(2)}***", text)
    return _KEY.sub("tsk_***", text)


class RedactSecretsFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        # NEDEN format first, then replace msg and drop args: a secret may sit in the
        # arguments (`log.info("headers=%s", headers)`), which are merged only at format time.
        record.msg = redact(record.getMessage())
        record.args = None
        # NEDEN: tracebacks are rendered later by the formatter; render and redact them here
        # so a key inside an exception message never reaches the log in plain text.
        if record.exc_info:
            record.exc_text = redact(logging.Formatter().formatException(record.exc_info))
            record.exc_info = None
        if record.stack_info:
            record.stack_info = redact(record.stack_info)
        return True
