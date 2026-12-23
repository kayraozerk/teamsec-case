"""Tiny .env loader.

NEDEN: We avoid an extra dependency (python-dotenv) for 15 lines of code. Real environment
variables always win over the file, so Docker/CI configuration is never overridden.
"""

import os
from pathlib import Path


def load_dotenv(path: Path) -> None:
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def env(name: str, default: str | None = None, *, required: bool = False) -> str:
    value = os.environ.get(name, default)
    if required and not value:
        from django.core.exceptions import ImproperlyConfigured

        raise ImproperlyConfigured(f"Environment variable {name} is required")
    return value or ""


def secret_key(debug: bool) -> str:
    """NEDEN: plan §5.1 L9 — refuse to start with a missing or placeholder key outside DEBUG."""
    value = env("SECRET_KEY", required=True)
    if value.startswith("change-me") and not debug:
        from django.core.exceptions import ImproperlyConfigured

        raise ImproperlyConfigured("SECRET_KEY is still the .env.example placeholder")
    return value


def env_int(name: str, default: int) -> int:
    return int(os.environ.get(name, default))


def env_bool(name: str, default: bool = False) -> bool:
    return os.environ.get(name, str(default)).lower() in {"1", "true", "yes", "on"}


def parse_bank_keys(raw: str) -> dict[str, str]:
    """`BANK001:key1,BANK002:key2` -> {tenant: key}. Tenants are data, not code."""
    pairs = (item.partition(":") for item in raw.split(",") if item.strip())
    return {t.strip(): k.strip() for t, _, k in pairs if t.strip() and k.strip()}
