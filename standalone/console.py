"""Same-origin HTML console. Operator actions run through the registered facility API."""

import json
from contextlib import suppress
from importlib import import_module, resources
from io import BytesIO
from urllib.parse import unquote, urlencode, urlsplit

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import authenticate, login, logout
from django.core.exceptions import BadRequest, PermissionDenied
from django.core.handlers.wsgi import WSGIRequest
from django.http import Http404, HttpResponse, HttpResponseRedirect
from django.http.response import HttpResponseBase
from django.shortcuts import render
from django.urls import NoReverseMatch, resolve, reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect, ensure_csrf_cookie
from django.views.decorators.http import (
    require_GET,
    require_http_methods,
    require_POST,
    require_safe,
)
from rest_framework.exceptions import APIException

from . import operators

SECTIONS = {
    "bench-overview": ("Bench overview", "console_overview"),
    "worklist": ("Worklist", "console_clinical"),
    "clinical-review": ("Clinical review", "console_clinical"),
    "settings": ("Settings", "console_setup"),
}
OVERVIEW = "bench-overview"
# Old tabs that are now part of Settings, so saved links keep working.
MOVED = {
    "machine-setup": {"step": "3"},
    "facility-setup": {},
    "mapping-approvals": {"matches": "1"},
}
ASSETS = {
    "console.css": "text/css; charset=utf-8",
    "care-tokens.css": "text/css; charset=utf-8",
    "care-logo.svg": "image/svg+xml",
    "nav.svg": "image/svg+xml",
    "figtree.woff2": "font/woff2",
    "THIRD_PARTY_NOTICES.txt": "text/plain; charset=utf-8",
}


class ConsoleError(Exception):
    def __init__(self, status, detail):
        super().__init__(detail)
        self.status = status
        self.detail = detail


def _message(value):
    """Turn DRF validation details into plain, template-escaped field messages."""
    if isinstance(value, dict):
        return " ".join(
            ("" if key in {"non_field_errors", "detail"} else f"{key}: ")
            + _message(item)
            for key, item in value.items()
        )
    if isinstance(value, list):
        return " ".join(_message(item) for item in value)
    return str(value)


def _home():
    return reverse("console-facility", kwargs={"facility": operators.facility_uuid()})


def _next_target(candidate):
    """Only this installation's canonical facility page is a valid return target."""
    fallback = _home()
    if (
        not candidate
        or len(candidate) > 4096
        or "\\" in candidate
        or any(ord(c) < 32 for c in candidate)
    ):
        return fallback
    try:
        url = urlsplit(candidate)
    except ValueError:
        return fallback
    if url.netloc or url.scheme or url.path.rstrip("/") != fallback:
        return fallback
    return fallback + ("?" + url.query if url.query else "")


def _login_redirect(next_url):
    return HttpResponseRedirect(
        reverse("console-login") + "?" + urlencode({"next": next_url})
    )


class FacilityAPI:
    def __init__(self, request, facility_id, tab):
        self.request = request
        self.facility_id = facility_id
        self.tab = tab
        self.path = reverse("console-facility", kwargs={"facility": facility_id})

    def url(self, **query):
        params = {"tab": self.tab, **query}
        return self.path + "?" + urlencode(params, doseq=True)

    def redirect(self, message="", **query):
        if message:
            messages.success(self.request, message)
        return HttpResponseRedirect(self.url(**query), status=303)

    def post(self, name, data=None, **route_kwargs):
        return self(name, method="POST", data=data, **route_kwargs)

    def __call__(self, name, *, method="GET", data=None, query=None, **route_kwargs):
        """Re-enter DRF with the browser's authenticated session and submitted CSRF token.

        A fresh input stream lets the endpoint parse its normal JSON contract while
        the outer HTML request retains its form body. The target is a reversed,
        facility-scoped URL. SessionAuthentication and all endpoint grants still run.
        """
        if method not in {"GET", "POST"} or (
            method == "POST" and self.request.method != "POST"
        ):
            raise ConsoleError(405, "Use a submitted form for this operation.")
        if "facility_id" in route_kwargs:
            raise ConsoleError(403, "Choose a record from this facility.")
        try:
            path = reverse(
                name, kwargs={"facility_id": self.facility_id, **route_kwargs}
            )
        except NoReverseMatch as exc:
            raise ConsoleError(400, "Choose a valid facility record.") from exc
        if not path.startswith(f"/api/labconnect/v1/facilities/{self.facility_id}/"):
            raise ConsoleError(403, "Choose an operation in this facility.")
        match = resolve(unquote(path))
        body = (
            json.dumps(data if data is not None else {}, default=str).encode()
            if method == "POST"
            else b""
        )
        meta = {
            **self.request.META,
            "REQUEST_METHOD": method,
            "PATH_INFO": unquote(path),
            "QUERY_STRING": urlencode(query or {}, doseq=True),
            "HTTP_ACCEPT": "application/json",
            "CONTENT_TYPE": "application/json",
            "CONTENT_LENGTH": str(len(body)),
            "wsgi.input": BytesIO(body),
            "wsgi.url_scheme": self.request.scheme,
            "SCRIPT_NAME": "",
        }
        meta.pop("HTTP_AUTHORIZATION", None)
        if method == "POST":
            submitted = self.request.POST.get(
                "csrfmiddlewaretoken"
            ) or self.request.META.get(settings.CSRF_HEADER_NAME, "")
            meta[settings.CSRF_HEADER_NAME] = submitted
        inner = WSGIRequest(meta)
        inner.session = self.request.session
        inner.user = self.request.user
        inner.resolver_match = match
        response = match.func(inner, *match.args, **match.kwargs)
        if hasattr(response, "render"):
            response.render()
        value = json.loads(response.content) if response.content else None
        if not 200 <= response.status_code < 300:
            raise ConsoleError(
                response.status_code,
                _message(value) or "The request could not be completed.",
            )
        return value


@never_cache
@require_GET
def home(request):
    suffix = request.GET.urlencode()
    dest = _home() + ("?" + suffix if suffix else "")
    if request.user.is_authenticated:
        return HttpResponseRedirect(dest)
    if suffix:
        return _login_redirect(dest)
    return HttpResponseRedirect(reverse("console-login"))


@never_cache
@require_http_methods(["GET", "POST"])
@csrf_protect
@ensure_csrf_cookie
def sign_in(request):
    data = request.POST if request.method == "POST" else request.GET
    target = _next_target(data.get("next", ""))
    if (
        request.method == "GET"
        and operators.permissions(request.user, operators.facility_uuid())["read"]
    ):
        return HttpResponseRedirect(target)
    context = {"next": target, "title": "Sign in"}
    if request.method == "POST":
        username = data.get("username", "")
        password = data.get("password", "")
        user = (
            authenticate(request, username=username, password=password)
            if username and password
            else None
        )
        if (
            user is not None
            and operators.permissions(user, operators.facility_uuid())["read"]
        ):
            login(request, user)
            return HttpResponseRedirect(target, status=303)
        context.update(
            error="The username or password is not right. Check Caps Lock and try again. "
            "Use your Lab Connect password, not your CARE password.",
            username_value=username,
        )
        return render(request, "standalone/console/login.html", context, status=401)
    return render(request, "standalone/console/login.html", context)


@never_cache
@require_POST
@csrf_protect
def sign_out(request):
    logout(request)
    return HttpResponseRedirect(reverse("console-login"), status=303)


def _error(request, status, detail, context=None):
    return render(
        request,
        "standalone/console/error.html",
        {
            **(context or {}),
            "username": request.user.get_username()
            if request.user.is_authenticated
            else "",
            "auto_refresh": False,
            "error": detail,
            "title": "Request could not be completed",
        },
        status=status,
    )


@never_cache
def csrf_failure(request, reason=""):
    if request.path_info.startswith("/api/"):
        return operators.csrf_failure(request, reason)
    return _error(request, 403, "Refresh this page and submit the form again.")


@never_cache
@require_http_methods(["GET", "POST"])
@csrf_protect
def facility_page(request, facility):
    if not request.user.is_authenticated:
        if request.method == "POST":
            messages.warning(
                request, "You were signed out, so your last change was not saved."
            )
        return _login_redirect(request.get_full_path())
    grants = operators.permissions(request.user, facility)
    if not grants["read"]:
        return _error(request, 403, "Access to this facility is not authorized.")
    tab = request.GET.get("tab") or OVERVIEW
    if tab in MOVED and request.method == "GET":
        query = request.GET.copy()
        for key, value in {"tab": "settings", **MOVED[tab]}.items():
            query[key] = value
        return HttpResponseRedirect(request.path + "?" + query.urlencode())
    if tab not in SECTIONS:
        return _error(request, 404, "This console section was not found.")
    if tab == "clinical-review" and not grants["review"]:
        return _error(
            request, 403, "Clinical review requires the review role at this facility."
        )
    api = FacilityAPI(request, facility, tab)
    title, module = SECTIONS[tab]
    context = {
        "tab": tab,
        "title": title,
        "console_path": api.path,
        "tabs": [
            {"key": key, "label": value[0], "url": api.url(tab=key)}
            for key, value in SECTIONS.items()
            if key != "clinical-review" or grants["review"]
        ],
        "permissions": grants,
        "facility_name": settings.LABCONNECT_FACILITY_NAME,
        "tenant": operators.tenant(),
        "username": request.user.get_username(),
        "auto_refresh": (
            tab == OVERVIEW
            and request.method == "GET"
            and not (set(request.GET) - {"tab"})
        ),
    }
    try:
        dashboard = api("lc-dashboard")
        context["dashboard"] = dashboard
        section = import_module("standalone." + module)
        handler = (
            getattr(section, "action", None)
            if request.method == "POST"
            else section.page_context
        )
        if handler is None:
            raise ConsoleError(405, "This page is read-only.")
        result = handler(request, tab, dashboard, api)
        if isinstance(result, HttpResponseBase):
            return result
        context.update(result)
    except ConsoleError as exc:
        if (
            request.method == "POST"
            and exc.status in {400, 409, 503}
            and "dashboard" in context
        ):
            # A refused form stays on its page, with the reason on top.
            with suppress(ConsoleError):
                context.update(section.page_context(request, tab, dashboard, api))
                context["form_error"] = exc.detail
                page = f"standalone/console/{tab}.html"
                return render(request, page, context, status=exc.status)
        return _error(request, exc.status, exc.detail, context)
    except APIException as exc:
        return _error(request, exc.status_code, _message(exc.detail), context)
    except PermissionDenied:
        return _error(
            request,
            403,
            "This operation requires additional facility permissions.",
            context,
        )
    except BadRequest as exc:
        return _error(request, 400, str(exc) or "Check the submitted form.", context)
    except Http404:
        return _error(request, 404, "This facility record was not found.", context)
    return render(request, f"standalone/console/{tab}.html", context)


@require_safe
def asset(request, filename):
    if filename not in ASSETS:
        raise Http404
    path = resources.files("standalone").joinpath("static", "standalone", filename)
    if not path.is_file():
        raise Http404
    response = HttpResponse(path.read_bytes(), content_type=ASSETS[filename])
    response["Cache-Control"] = "public, max-age=0, must-revalidate"
    return response
