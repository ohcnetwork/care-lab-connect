"""Lab Connect settings. This process has no CARE database connection."""

import os
import zoneinfo

from django.core.exceptions import ImproperlyConfigured
from environ import Env

SECRET_KEY = os.environ["LABCONNECT_SECRET_KEY"]
if not SECRET_KEY.strip():
    raise ImproperlyConfigured("Set LABCONNECT_SECRET_KEY to a private random secret.")
DEBUG = False
LABCONNECT_DEMO = Env().bool("LABCONNECT_DEMO", default=False)
LABCONNECT_TENANT = os.environ["LABCONNECT_TENANT"]
LABCONNECT_FACILITY_ID = os.environ["LABCONNECT_FACILITY_ID"]
LABCONNECT_FACILITY_NAME = os.getenv("LABCONNECT_FACILITY_NAME", "Laboratory")
LABCONNECT_SILENCE_MINUTES = Env().int("LABCONNECT_SILENCE_MINUTES", default=30)


def lab_hours(value):
    """Two local hours (start,end) when results-only analyzers are expected to send results."""
    if value.strip().lower() in {"", "off"}:
        return None
    try:
        hours = [int(h) % 24 for h in value.split(",")]
        assert len(hours) == 2
    except (ValueError, AssertionError):
        raise ImproperlyConfigured(
            "Set LABCONNECT_LAB_HOURS to two local hours, for example 8,18, or off."
        ) from None
    return hours


LABCONNECT_LAB_HOURS = lab_hours(os.getenv("LABCONNECT_LAB_HOURS", "8,18"))
CARE_WEB_URL = os.environ["CARE_WEB_URL"]
DATABASES = {"default": Env.db_url_config(os.environ["LABCONNECT_DATABASE_URL"])}
if DATABASES["default"]["ENGINE"] != "django.db.backends.postgresql":
    raise ImproperlyConfigured("Lab Connect requires its own PostgreSQL database.")

ALLOWED_HOSTS = Env().list(
    "LABCONNECT_ALLOWED_HOSTS", default=["localhost", "127.0.0.1"]
)
CSRF_TRUSTED_ORIGINS = Env().list("LABCONNECT_TRUSTED_ORIGINS", default=[])
ROOT_URLCONF = "lc_server.urls"
WSGI_APPLICATION = "lc_server.wsgi.application"
INSTALLED_APPS = [
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "rest_framework",
    "standalone",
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
AUTH_PASSWORD_VALIDATORS = [
    {
        "NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"
    },
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]
CSRF_FAILURE_VIEW = "standalone.console.csrf_failure"
SESSION_COOKIE_NAME = "labconnect_session"
CSRF_COOKIE_NAME = "labconnect_csrf"
SESSION_COOKIE_SECURE = not LABCONNECT_DEMO
CSRF_COOKIE_SECURE = not LABCONNECT_DEMO
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_AGE = 8 * 60 * 60
SESSION_COOKIE_SAMESITE = "Lax"
SECURE_CONTENT_TYPE_NOSNIFF = True
SECURE_REFERRER_POLICY = "same-origin"
# Enable only behind a proxy that replaces client-supplied forwarding headers.
if Env().bool("LABCONNECT_TRUST_PROXY", default=False):
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": [
        "rest_framework.authentication.SessionAuthentication"
    ],
    "DEFAULT_PERMISSION_CLASSES": ["rest_framework.permissions.IsAuthenticated"],
    "DEFAULT_RENDERER_CLASSES": ["rest_framework.renderers.JSONRenderer"],
    "UNAUTHENTICATED_USER": None,
}
USE_TZ = True
# Storage stays UTC; this is the lab's zone for display and local dates.
TIME_ZONE = os.getenv("LABCONNECT_TIME_ZONE") or "UTC"
try:
    zoneinfo.ZoneInfo(TIME_ZONE)
except (zoneinfo.ZoneInfoNotFoundError, ValueError):
    raise ImproperlyConfigured(
        f"LABCONNECT_TIME_ZONE={TIME_ZONE!r} is not a known time zone."
        " Use an IANA name like Region/City."
    ) from None
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.messages.context_processors.messages",
            ]
        },
    }
]
STATIC_URL = "/static/"
MESSAGE_STORAGE = "django.contrib.messages.storage.session.SessionStorage"
