"""DataDesk settings.

Two environments (D-67):
- local (default): the private synthetic development cluster; credentials come from .local/settings.json.
- production (DATADESK_ENV=production): every secret comes from the environment or a *_FILE path
  (systemd credentials, container secrets); HTTPS-only cookies, HSTS, explicit hosts and origins,
  JSON logs. `manage.py diagnose --production` and `manage.py check --deploy` validate it.
"""
import json
import os
import re
import sys
from pathlib import Path

from django.core.exceptions import ImproperlyConfigured

from .live_budget import LOCK_ENV, inherited_lock

BASE_DIR = Path(__file__).resolve().parent.parent
STATE = Path(os.environ.get("DATADESK_STATE", BASE_DIR / ".local")).resolve()
ENVIRONMENT = os.environ.get("DATADESK_ENV", "local")
if ENVIRONMENT not in ("local", "production"):
    raise ImproperlyConfigured("DATADESK_ENV must be local or production.")
PRODUCTION = ENVIRONMENT == "production"


def secret(name):
    """A secret from NAME or from the file named by NAME_FILE (never logged)."""
    path = os.environ.get(f"{name}_FILE")
    if path:
        try:
            return Path(path).read_text().strip()
        except OSError as exc:
            raise ImproperlyConfigured(f"{name}_FILE cannot be read.") from exc
    return os.environ.get(name, "")


def listed(name):
    return [part.strip() for part in os.environ.get(name, "").split(",") if part.strip()]


config_path = STATE / "settings.json"
# Production never falls back to the local development credential file.
config = json.loads(config_path.read_text()) if config_path.exists() and not PRODUCTION else {}
SECRET_KEY = secret("DATADESK_SECRET_KEY") or config.get("secret_key")
if not SECRET_KEY:
    raise ImproperlyConfigured("Run the local database setup or set DATADESK_SECRET_KEY.")
if PRODUCTION and (len(SECRET_KEY) < 50 or len(set(SECRET_KEY)) < 5):
    raise ImproperlyConfigured("Production needs a random DATADESK_SECRET_KEY of at least 50 characters.")
DEBUG = False
ALLOWED_HOSTS = ["localhost", "127.0.0.1", "[::1]"]
if PRODUCTION:
    ALLOWED_HOSTS = listed("DATADESK_ALLOWED_HOSTS")
    if not ALLOWED_HOSTS or "*" in ALLOWED_HOSTS:
        raise ImproperlyConfigured("Production needs explicit DATADESK_ALLOWED_HOSTS (no wildcard).")
    CSRF_TRUSTED_ORIGINS = listed("DATADESK_CSRF_TRUSTED_ORIGINS")
    if any(not origin.startswith("https://") for origin in CSRF_TRUSTED_ORIGINS):
        raise ImproperlyConfigured("DATADESK_CSRF_TRUSTED_ORIGINS must be https:// origins.")
INSTALLED_APPS = [
    "django.contrib.auth", "django.contrib.contenttypes", "django.contrib.sessions",
    "django.contrib.messages", "django.contrib.staticfiles", "desk",
]
MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    *(["whitenoise.middleware.WhiteNoiseMiddleware"] if PRODUCTION else []),
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware", "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware", "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "config.security.ContentSecurityPolicyMiddleware",
]
ROOT_URLCONF = "config.urls"
WSGI_APPLICATION = "config.wsgi.application"
TEMPLATES = [{
    "BACKEND": "django.template.backends.django.DjangoTemplates", "APP_DIRS": True,
    "OPTIONS": {"context_processors": [
        "django.template.context_processors.request", "django.contrib.auth.context_processors.auth",
        "django.contrib.messages.context_processors.messages",
    ]},
}]
testing = "test" in sys.argv
evaluation_db = os.environ.get("DATADESK_OPENAI_EVAL_DB", "")
if evaluation_db and not re.fullmatch(r"test_datadesk_openai_[a-z0-9_]{1,24}", evaluation_db):
    raise ImproperlyConfigured("Use a dedicated test_datadesk_openai_ database for evaluation.")
# The browser pilot uses its own fictional database. Only this name enables extracted-claim disclosure.
synthetic_db = os.environ.get("DATADESK_SYNTHETIC_DB", "")
if synthetic_db and not re.fullmatch(r"datadesk_synthetic_[a-z0-9_]{1,24}", synthetic_db):
    raise ImproperlyConfigured("Use a dedicated datadesk_synthetic_ database for the browser pilot.")
if synthetic_db and evaluation_db:
    raise ImproperlyConfigured("Choose either the evaluation database or the synthetic pilot database.")
test_name = os.environ.get("DATADESK_TEST_NAME", "test_datadesk_checks")
if not re.fullmatch(r"test_datadesk_[a-z0-9_]{1,36}", test_name):
    raise ImproperlyConfigured("Test databases must use a dedicated test_datadesk_ name.")
# Three roles: tests use desk_test; `migrate` (or DATADESK_DB_ROLE=owner) uses the schema owner;
# everything else, including the web app, uses desk_app, which cannot alter tables or triggers.
db_role = "test" if testing else (
    "owner" if sys.argv[1:2] == ["migrate"] or os.environ.get("DATADESK_DB_ROLE") == "owner" else "app")
DATABASES = {"default": {
    "ENGINE": "django.db.backends.postgresql",
    "HOST": os.environ.get("DATADESK_DB_HOST", str(STATE / "socket")),
    "PORT": os.environ.get("DATADESK_DB_PORT", "55439"),
    "NAME": "datadesk_checks" if testing else (
        evaluation_db or synthetic_db or os.environ.get("DATADESK_DB_NAME", "") or "datadesk"),
    "USER": os.environ.get(f"DATADESK_DB_{db_role.upper()}_USER")
    or {"test": "desk_test", "owner": "desk_owner", "app": "desk_app"}[db_role],
    "PASSWORD": (secret(f"DATADESK_DB_{db_role.upper()}_PASSWORD") or secret("DATADESK_DB_PASSWORD")
                 or config.get(f"{db_role}_password", "")),
    "CONN_MAX_AGE": int(os.environ.get("DATADESK_DB_CONN_MAX_AGE", "60" if PRODUCTION else "0")),
    "CONN_HEALTH_CHECKS": PRODUCTION,
    "OPTIONS": {"connect_timeout": 5, **({"sslmode": os.environ["DATADESK_DB_SSLMODE"]}
                                         if os.environ.get("DATADESK_DB_SSLMODE") else {})},
    "TEST": {"NAME": test_name},
}}
if PRODUCTION and not re.fullmatch(r"[a-z][a-z0-9_]{0,62}", DATABASES["default"]["NAME"]):
    raise ImproperlyConfigured("DATADESK_DB_NAME must be a plain lower-case PostgreSQL name.")
STATIC_URL = "/static/"
STATIC_ROOT = Path(os.environ.get("DATADESK_STATIC_ROOT", STATE / "static"))
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
LOGIN_URL = "/accounts/login/"
LOGIN_REDIRECT_URL = "/"
LOGOUT_REDIRECT_URL = LOGIN_URL
LANGUAGE_CODE = "en-nz"
TIME_ZONE = "Pacific/Auckland"
USE_TZ = True
AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator", "OPTIONS": {"min_length": 12}},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]
# A working day. Closing the browser ends the session on a shared workstation.
SESSION_COOKIE_AGE = 8 * 60 * 60
SESSION_EXPIRE_AT_BROWSER_CLOSE = True
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = "Strict"
CSRF_COOKIE_SAMESITE = "Strict"
SECURE_CONTENT_TYPE_NOSNIFF = True
SECURE_REFERRER_POLICY = "same-origin"
DATA_UPLOAD_MAX_NUMBER_FIELDS = 120
DATA_UPLOAD_MAX_MEMORY_SIZE = 3 * 1024 * 1024
FILE_UPLOAD_HANDLERS = ["config.upload.BoundedUploadHandler"]
X_FRAME_OPTIONS = "DENY"

if PRODUCTION:
    # TLS terminates at the reverse proxy (deploy/Caddyfile) or at gunicorn itself.
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True
    SESSION_COOKIE_NAME = "__Host-datadesk_session"
    SECURE_SSL_REDIRECT = os.environ.get("DATADESK_SSL_REDIRECT", "1") == "1"
    SECURE_REDIRECT_EXEMPT = [r"^health/"]
    if os.environ.get("DATADESK_BEHIND_PROXY", "1") == "1":
        SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
    SECURE_HSTS_SECONDS = int(os.environ.get("DATADESK_HSTS_SECONDS", "31536000"))
    SECURE_HSTS_INCLUDE_SUBDOMAINS = os.environ.get("DATADESK_HSTS_SUBDOMAINS", "1") == "1"
    SECURE_HSTS_PRELOAD = False
    SECURE_CROSS_ORIGIN_OPENER_POLICY = "same-origin"
    STORAGES = {"default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
                "staticfiles": {"BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage"}}
    # Django 5.2 deploy check W021 asks for preload; it is left off until the domain is decided (DEPLOYMENT.md).
    SILENCED_SYSTEM_CHECKS = ["security.W021"]

# Sanitized structured logs: no message text, request bodies, query strings or credentials (D-67).
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "filters": {"sanitize": {"()": "config.logs.Sanitize"}},
    "formatters": {"json": {"()": "config.logs.JsonFormatter"},
                   "plain": {"format": "%(asctime)s %(levelname)s %(name)s %(message)s"}},
    "handlers": {"console": {"class": "logging.StreamHandler", "filters": ["sanitize"],
                             "formatter": "json" if PRODUCTION else "plain"}},
    "root": {"handlers": ["console"], "level": "WARNING"},
    "loggers": {
        "django.request": {"handlers": ["console"], "level": "ERROR", "propagate": False},
        "django.security": {"handlers": ["console"], "level": "WARNING", "propagate": False},
        "datadesk": {"handlers": ["console"], "level": os.environ.get("DATADESK_LOG_LEVEL", "INFO"),
                     "propagate": False},
    },
}
if testing:
    for name in ("datadesk", "django.request", "django.security"):
        LOGGING["loggers"][name]["level"] = "CRITICAL"
# Data retention (D-69): provisional fictional-testing defaults; a customer policy replaces them.
DATADESK_RETENTION = json.loads(os.environ.get("DATADESK_RETENTION", "{}") or "{}")
DATADESK_BACKUP_DIR = Path(os.environ.get("DATADESK_BACKUP_DIR", STATE / "backups"))
# One customer per database (D-68). When set, the app serves only this workspace name.
DATADESK_WORKSPACE = os.environ.get("DATADESK_WORKSPACE", "")


# The hosted provider starts disabled and can only dispatch from a dedicated synthetic database.
DATADESK_OPENAI_NETWORK = (bool(evaluation_db or synthetic_db) and not testing
                           and inherited_lock(STATE, os.environ.pop(LOCK_ENV, "")))
# Every record in a designated synthetic database is fictional, so the pilot may use extracted claims.
DATADESK_AI_SYNTHETIC = bool(synthetic_db) and not testing
DATADESK_OPENAI_ENABLED = os.environ.get("DATADESK_OPENAI_ENABLED") == "1"
DATADESK_OPENAI_KEY = secret("DATADESK_OPENAI_KEY") if DATADESK_OPENAI_ENABLED else ""
DATADESK_OPENAI_PRICING = os.environ.get("DATADESK_OPENAI_PRICING", "")
DATADESK_OPENAI_AGENT_REASONING = os.environ.get("DATADESK_OPENAI_AGENT_REASONING", "none")
DATADESK_OPENAI_SERVICE_TIER = os.environ.get("DATADESK_OPENAI_SERVICE_TIER", "default")      # "fast" costs twice as much (D-161)
# Session 16: model-led turns with DataDesk tools (on for the live pilot launcher; "0" keeps the Session 15 path).
DATADESK_AI_AGENT = os.environ.get("DATADESK_AI_AGENT", "0") == "1"
# Session 22: evaluation diagnostics. Logs the masked tool arguments of model-led turns (never on by default).
DATADESK_AI_TRACE = os.environ.get("DATADESK_AI_TRACE", "0") == "1"
# Session 27 (D-164): ask the model on every turn, also when DataDesk's own words are the whole answer. Off in normal use. The
# disclosure tests switch it on, so every projection DataDesk can build is serialized and checked.
DATADESK_AI_EVERY_TURN = os.environ.get("DATADESK_AI_EVERY_TURN", "0") == "1"
# Session 24 (D-133): model-led planning. Live turns skip DataDesk's pre-emptive local routes and pre-runs; the model
# plans every step with DataDesk's validated tools (safety refusals and clarification continuation stay local).
DATADESK_AI_PLANNER = os.environ.get("DATADESK_AI_PLANNER", "0") == "1"
DATADESK_AI = {
    "provider": os.environ.get("DATADESK_AI_PROVIDER", "simulated"),
    "model": os.environ.get("DATADESK_OPENAI_MODEL", ""),
    "budget_nzd": os.environ.get("DATADESK_OPENAI_BUDGET_NZD", "0"),
    "max_tool_rounds": 4,
    "max_tool_calls": 8,
}
if DATADESK_AI["provider"] == "openai":
    for key, name in (("max_payload_bytes", "DATADESK_OPENAI_REQUEST_BYTES"),
                      ("max_response_bytes", "DATADESK_OPENAI_RESPONSE_BYTES"),
                      ("max_output_tokens", "DATADESK_OPENAI_OUTPUT_TOKENS")):
        value = os.environ.get(name)
        if value is not None:
            DATADESK_AI[key] = int(value) if re.fullmatch(r"[0-9]{1,6}", value) else value
