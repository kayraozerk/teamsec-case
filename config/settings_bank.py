"""Settings for the simulated external bank (separate process, port 8001).

NEDEN ayrı settings: the bank is "someone else's system". It has no database (task item 1
allows "JSON file or simple DB"; we use files + manifest.json), no access to the warehouse,
and the adapter can only reach it over HTTP.
"""

from pathlib import Path

from config.env import env, env_bool, env_int, load_dotenv, secret_key

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")

DEBUG = env_bool("DEBUG", False)
SECRET_KEY = secret_key(DEBUG)
ALLOWED_HOSTS = [h for h in env("ALLOWED_HOSTS", "localhost,127.0.0.1,bank").split(",") if h]

INSTALLED_APPS = ["external_bank"]
MIDDLEWARE = ["django.middleware.common.CommonMiddleware"]
ROOT_URLCONF = "config.urls_bank"
WSGI_APPLICATION = "config.wsgi_bank.application"
APPEND_SLASH = False
DATABASES: dict = {}
USE_TZ = True
TIME_ZONE = "Europe/Istanbul"

BANK_STORAGE = Path(env("BANK_STORAGE", str(BASE_DIR / "bank_storage")))
MAX_UPLOAD_FILE_BYTES = env_int("MAX_UPLOAD_FILE_BYTES", 268_435_456)  # 256 MiB, plan §3.7
MAX_UPLOAD_REQUEST_BYTES = env_int("MAX_UPLOAD_REQUEST_BYTES", 545_259_520)  # 520 MiB
FILE_UPLOAD_HANDLERS = ["external_bank.upload_handler.LimitedTemporaryFileUploadHandler"]


def _parse_bank_keys(raw: str) -> dict[str, str]:
    """`BANK001:key1,BANK002:key2` -> {tenant: key}. Tenants are data, not code."""
    pairs = (item.partition(":") for item in raw.split(",") if item.strip())
    return {t.strip(): k.strip() for t, _, k in pairs if t.strip() and k.strip()}


# NEDEN required: a bank with no keys would reject everything; fail loudly at startup instead.
BANK_KEYS = _parse_bank_keys(env("BANK_KEYS", required=True))
# NEDEN 2.5 MB: anything bigger is streamed to a temp file on disk, never held in memory.
FILE_UPLOAD_MAX_MEMORY_SIZE = 2_621_440

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "handlers": {"console": {"class": "logging.StreamHandler"}},
    "root": {"handlers": ["console"], "level": env("LOG_LEVEL", "INFO")},
}
