"""Lab Connect settings. This process has no CARE database connection."""

import os

from django.core.exceptions import ImproperlyConfigured
from environ import Env

SECRET_KEY = os.environ["LABCONNECT_SECRET_KEY"]
if not SECRET_KEY.strip():
    raise ImproperlyConfigured("Set LABCONNECT_SECRET_KEY to a private random secret.")
DEBUG = False
LABCONNECT_DEMO = Env().bool("LABCONNECT_DEMO", default=False)
# The CARE connection normally comes from the setup page (standalone/site.py). These env
# values apply only until it is saved there, for installs that predate the page.
LABCONNECT_TENANT = os.getenv("LABCONNECT_TENANT") or "labconnect"
LABCONNECT_FACILITY_ID = os.getenv("LABCONNECT_FACILITY_ID", "")
LABCONNECT_FACILITY_NAME = os.getenv("LABCONNECT_FACILITY_NAME", "Laboratory")
CARE_WEB_URL = os.getenv("CARE_WEB_URL", "")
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
TIME_ZONE = "UTC"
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
