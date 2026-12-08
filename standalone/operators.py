"""Local operator authentication for a single tenant/facility Lab Connect installation."""

import hashlib
import json
import uuid

from django.conf import settings
from django.contrib.auth import authenticate, login, logout
from django.core.exceptions import ImproperlyConfigured
from django.http import JsonResponse
from django.middleware.csrf import get_token
from django.urls import path
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect, ensure_csrf_cookie
from django.views.decorators.http import require_GET, require_POST
from rest_framework.exceptions import PermissionDenied

from . import site

ROLES = ("read", "review", "approve", "manage")
# Namespace for stable public operator references in activation and audit evidence.
OPERATOR_NAMESPACE = uuid.UUID("c0e32375-36be-45fc-b169-3d9dbf7cb638")


def tenant():
    value = getattr(settings, "LABCONNECT_TENANT", "")
    if not isinstance(value, str) or not value.strip():
        raise ImproperlyConfigured("Set LABCONNECT_TENANT.")
    return value


def facility_uuid():
    if facility := site.facility_id():
        return facility
    raise ImproperlyConfigured("Choose the CARE facility on the setup page.")


def installer(user):
    """Field-team accounts (labconnect_operator --installer): setup page plus every role."""
    return bool(user.is_authenticated and user.is_active and user.is_staff)


def role_names():
    """Bind grants to both the configured CARE deployment and external facility UUID."""
    scope = hashlib.sha256(tenant().encode()).hexdigest()
    prefix = f"labconnect:{scope}:{facility_uuid()}:"
    return {role: prefix + role for role in ROLES}


def operator_identifier(user):
    return uuid.uuid5(OPERATOR_NAMESPACE, f"{tenant()}\0{facility_uuid()}\0{user.pk}")


def permissions(user, facility):
    grants = dict.fromkeys(ROLES, False)
    if (
        not user.is_authenticated
        or not user.is_active
        or str(facility) != str(facility_uuid())
    ):
        return grants
    if installer(user):
        return dict.fromkeys(ROLES, True)
    names = role_names()
    memberships = set(
        user.groups.filter(name__in=names.values()).values_list("name", flat=True)
    )
    for role, name in names.items():
        grants[role] = name in memberships
    # All operational roles include dashboard access. No role implies another write grant.
    grants["read"] = bool(memberships)
    return grants


def operator_scope(request, facility_id, permission):
    if not permissions(request.user, facility_id).get(permission, False):
        raise PermissionDenied("Access to this facility operation is not authorized.")
    return facility_uuid()


def session_info(request):
    facility = facility_uuid()
    granted = permissions(request.user, facility)
    signed_in = granted["read"]
    return JsonResponse(
        {
            "authenticated": signed_in,
            "csrf_token": get_token(request),
            "username": request.user.get_username() if signed_in else None,
            "operator_id": str(operator_identifier(request.user))
            if signed_in
            else None,
            "facility_id": str(facility) if signed_in else None,
            "facility_name": site.current()["facility_name"] if signed_in else None,
            "tenant": tenant() if signed_in else None,
            "care_web_url": site.current()["web_url"] or None if signed_in else None,
            "permissions": granted,
        }
    )


@never_cache
@require_GET
@ensure_csrf_cookie
def session(request):
    return session_info(request)


@never_cache
@require_POST
@csrf_protect
def sign_in(request):
    if request.content_type != "application/json":
        return JsonResponse({"detail": "Submit a JSON login request."}, status=415)
    try:
        data = json.loads(request.body)
    except (ValueError, UnicodeDecodeError):
        return JsonResponse({"detail": "Invalid login request."}, status=400)
    if not isinstance(data, dict) or not all(
        isinstance(data.get(field), str) and data[field]
        for field in ("username", "password")
    ):
        return JsonResponse({"detail": "Enter your username and password."}, status=400)
    user = authenticate(request, username=data["username"], password=data["password"])
    if user is None or not permissions(user, facility_uuid())["read"]:
        return JsonResponse(
            {"detail": "Unable to sign in with those credentials."}, status=401
        )
    login(request, user)
    return session_info(request)


@never_cache
@require_POST
@csrf_protect
def sign_out(request):
    logout(request)
    return session_info(request)


@never_cache
def csrf_failure(request, reason=""):
    return JsonResponse(
        {"detail": "Refresh the page to renew your CSRF token."}, status=403
    )


auth_urlpatterns = [
    path("session/", session, name="standalone-session"),
    path("login/", sign_in, name="standalone-login"),
    path("logout/", sign_out, name="standalone-logout"),
]
