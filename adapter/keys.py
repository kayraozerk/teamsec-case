"""API key generation and verification (plan §5.1 L1, KARARLAR K21).

Key format: ``tsk_<prefix8>_<secret>``. Only ``sha256(full key)`` is stored.
"""

import hashlib
import hmac
import re
import secrets

from django.utils import timezone

from adapter.models import ApiKey, Tenant

KEY_PREFIX = "tsk_"
_PREFIX_LEN = 8
_SECRET_START = len(KEY_PREFIX) + _PREFIX_LEN + 1  # after "tsk_" + 8 chars + "_"


def _digest(raw_key: str) -> str:
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


def generate_api_key(tenant: Tenant, name: str) -> str:
    """Create a key for `tenant` and return the plaintext. This is the ONLY time it exists.

    NEDEN the plaintext is returned, never stored: a DB leak then yields hashes of 256-bit
    random values, which cannot be reversed or guessed (so sha256 is enough, no bcrypt).
    NEDEN hex prefix: fixed 8 characters without '_' keep parsing trivial; it is not secret.
    """
    prefix = secrets.token_hex(_PREFIX_LEN // 2)
    raw_key = f"{KEY_PREFIX}{prefix}_{secrets.token_urlsafe(32)}"
    ApiKey.objects.create(tenant=tenant, prefix=prefix, key_hash=_digest(raw_key), name=name)
    return raw_key


_HEX8 = re.compile(r"[0-9a-f]{8}")


def verify_api_key(raw_key: str) -> ApiKey | None:
    """Return the active ApiKey row for `raw_key`, or None. Never says *why* it failed."""
    if not raw_key.startswith(KEY_PREFIX) or len(raw_key) <= _SECRET_START:
        return None
    if raw_key[_SECRET_START - 1] != "_":
        return None
    prefix = raw_key[len(KEY_PREFIX) : len(KEY_PREFIX) + _PREFIX_LEN]
    # NEDEN: reject non-hex prefixes before touching the DB (a NUL byte would be a 500).
    if not _HEX8.fullmatch(prefix):
        return None
    # NEDEN lookup by prefix, compare by hash: the index finds ONE candidate (the prefix is
    # public); the secret part is only ever compared through the constant-time function.
    row = ApiKey.objects.filter(prefix=prefix, revoked_at__isnull=True).first()
    if row is None:
        return None
    # NEDEN hmac.compare_digest: `==` returns at the first differing byte, which leaks how
    # many leading characters were right through response time.
    if not hmac.compare_digest(_digest(raw_key), row.key_hash):
        return None
    # NEDEN a plain UPDATE (not row.save()): one cheap statement, touches only this column.
    ApiKey.objects.filter(pk=row.pk).update(last_used_at=timezone.now())
    return row
