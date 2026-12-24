"""Settings for the adapter (web API + dashboard + worker).

The simulated bank runs as a separate process with config/settings_bank.py, so the bank and
the adapter never share a database or an in-process shortcut (they talk over HTTP only).
"""

from pathlib import Path

from config.env import env, env_bool, env_int, load_dotenv, parse_bank_keys, secret_key

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")

# NEDEN required: the app must refuse to start without a secret key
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
    "api.errors.RequestIdMiddleware",
    "django.middleware.security.SecurityMiddleware",
    # NEDEN: gunicorn does not serve files and Django does so only with DEBUG=true.
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "dashboard.middleware.UploadGuardMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "config.urls"
WSGI_APPLICATION = "config.wsgi.application"

# NEDEN APPEND_SLASH=False: the task fixes the paths (`POST /api/sync`); a 301 redirect to
# `/api/sync/` would drop the POST body for many clients.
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
        # NEDEN two identities: `POSTGRES_USER` (app_owner) owns the tables and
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
# NEDEN finders: WhiteNoise then reads dashboard/static/ directly, so there is no STATIC_ROOT and
# no `collectstatic` step to forget in the Docker build.
WHITENOISE_USE_FINDERS = True

LOGIN_URL = "dashboard:login"
LOGIN_REDIRECT_URL = "dashboard:home"
LOGOUT_REDIRECT_URL = "dashboard:login"

# Same limits and variables as in config/settings_bank.py: 256 MiB per file, 520 MiB in total.
MAX_UPLOAD_FILE_BYTES = env_int("MAX_UPLOAD_FILE_BYTES", 268_435_456)
MAX_UPLOAD_REQUEST_BYTES = env_int("MAX_UPLOAD_REQUEST_BYTES", 545_259_520)

REST_FRAMEWORK = {
    "DEFAULT_RENDERER_CLASSES": ["rest_framework.renderers.JSONRenderer"],
    "DEFAULT_PARSER_CLASSES": ["api.parsers.JSONParser"],
    # NEDEN ApiKeyAuthentication FIRST: DRF takes the 401 `WWW-Authenticate` header from the
    # first class; session auth has none and would turn "no credential" into 403.
    "DEFAULT_AUTHENTICATION_CLASSES": [
        "api.auth.ApiKeyAuthentication",
        "api.auth.TenantSessionAuthentication",
    ],
    # NEDEN secure by default: a new view without explicit permissions still requires a tenant.
    "DEFAULT_PERMISSION_CLASSES": ["api.auth.HasTenant"],
    "EXCEPTION_HANDLER": "api.errors.exception_handler",
    "UNAUTHENTICATED_USER": None,
}

# --- Adapter-specific settings -------------------------------------------------------
BANK_BASE_URL = env("BANK_BASE_URL", "http://localhost:8001")
# NEDEN: the adapter holds the per-tenant bank credential: it, not the caller, presents
# X-Bank-Key to the bank. Same BANK_KEYS env format as the bank process; never logged.
BANK_KEYS = parse_bank_keys(env("BANK_KEYS", ""))
POLL_INTERVAL = env_int("POLL_INTERVAL", 30)
LOAN_NORMALIZER_BIN = env("LOAN_NORMALIZER_BIN", "loan-normalizer")
FIELDS_CONTRACT = BASE_DIR / "adapter" / "contracts" / "fields.toml"

# Optional: an LLM for category values that the contract does not know (adapter/llm_mapper.py).
LLM_ENABLED = env_bool("LLM_ENABLED", False)
# NEDEN a local model by default: no value of a bank leaves the machine, and no key is needed.
LLM_BASE_URL = env("LLM_BASE_URL") or "http://localhost:8091/v1"
LLM_MODEL = env("LLM_MODEL") or "mlx-community/Qwen3-4B-Instruct-2507-4bit"
LLM_API_KEY = env("LLM_API_KEY")  # only for services that ask for one

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "filters": {"redact": {"()": "api.logfilters.RedactSecretsFilter"}},
    # NEDEN the filter sits on the handler: every record, from any logger, passes it.
    "handlers": {"console": {"class": "logging.StreamHandler", "filters": ["redact"]}},
    "root": {"handlers": ["console"], "level": env("LOG_LEVEL", "INFO")},
    # NEDEN: Django's own loggers have default handlers that would bypass the redact filter.
    "loggers": {
        "django": {"handlers": ["console"], "level": "INFO", "propagate": False},
        "django.server": {"handlers": ["console"], "level": "INFO", "propagate": False},
        # NEDEN: at DEBUG level httpcore logs every request header, also the bank key.
        "httpcore": {"level": "INFO"},
    },
}
