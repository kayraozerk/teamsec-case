"""Settings for the adapter (web API + dashboard + worker).

The simulated bank runs as a separate process with config/settings_bank.py, so the bank and
the adapter never share a database or an in-process shortcut (they talk over HTTP only).
"""

from pathlib import Path

from config.env import env, env_bool, env_int, load_dotenv, secret_key

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")

# NEDEN required: plan §5.1 L9 — the app must refuse to start without a secret key
# instead of silently using an insecure default.
DEBUG = env_bool("DEBUG", False)
SECRET_KEY = secret_key(DEBUG)
ALLOWED_HOSTS = [h for h in env("ALLOWED_HOSTS", "localhost,127.0.0.1").split(",") if h]

INSTALLED_APPS = [
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "rest_framework",
    "adapter",
    "api",
    "dashboard",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "config.urls"
WSGI_APPLICATION = "config.wsgi.application"

# NEDEN APPEND_SLASH=False: the task fixes the paths (`POST /api/sync`); a 301 redirect to
# `/api/sync/` would drop the POST body for many clients (plan §7).
APPEND_SLASH = False

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "HOST": env("POSTGRES_HOST", "localhost"),
        "PORT": env("POSTGRES_PORT", "5432"),
        "NAME": env("POSTGRES_DB", "teamsec"),
        # NEDEN two identities (plan §5.1 L6): `POSTGRES_USER` (app_owner) owns the tables and
        # runs migrations. web/worker set APP_DB_USER/APP_DB_PASSWORD (app_rw: no superuser,
        # no table ownership). Unset (local dev, CI, migrate container) = the owner is used.
        "USER": env("APP_DB_USER") or env("POSTGRES_USER", "app_owner"),
        "PASSWORD": env("APP_DB_PASSWORD") or env("POSTGRES_PASSWORD", ""),
        "CONN_MAX_AGE": env_int("CONN_MAX_AGE", 0),
    }
}

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
LANGUAGE_CODE = "en-us"
TIME_ZONE = "Europe/Istanbul"
USE_I18N = True
USE_TZ = True

STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"

REST_FRAMEWORK = {
    "DEFAULT_RENDERER_CLASSES": ["rest_framework.renderers.JSONRenderer"],
    "DEFAULT_PARSER_CLASSES": ["rest_framework.parsers.JSONParser"],
    # Authentication classes are added in WP08 (API key + session). Until then every
    # non-health endpoint simply does not exist.
    "DEFAULT_AUTHENTICATION_CLASSES": [],
    "DEFAULT_PERMISSION_CLASSES": [],
    "UNAUTHENTICATED_USER": None,
}

# --- Adapter-specific settings -------------------------------------------------------
BANK_BASE_URL = env("BANK_BASE_URL", "http://localhost:8001")
POLL_INTERVAL = env_int("POLL_INTERVAL", 30)
LOAN_NORMALIZER_BIN = env("LOAN_NORMALIZER_BIN", "loan-normalizer")
FIELDS_CONTRACT = BASE_DIR / "adapter" / "contracts" / "fields.toml"

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "handlers": {"console": {"class": "logging.StreamHandler"}},
    "root": {"handlers": ["console"], "level": env("LOG_LEVEL", "INFO")},
}
