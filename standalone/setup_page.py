"""First-run and later setup: CARE deployment, facility, service account, order locations, health.

Only installer accounts (labconnect_operator --installer) open it. The CARE admin who signs in
here is used once to create the role, service account and facility membership; their token
stays in the browser session until the facility is chosen and is never written to the database.
"""

import uuid

from django.contrib import messages
from django.db import transaction
from django.http import HttpResponseRedirect
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.http import require_http_methods

from . import operators, site
from .care_setup import Care, SetupFailed, new_password
from .models import CareConnection, Device, Gateway, Issue, Receipt

SESSION = "lc_setup_care"


def _url():
    return reverse("console-setup")


def _done(request, text=""):
    if text:
        messages.success(request, text)
    return HttpResponseRedirect(_url(), status=303)


def _admin(request):
    held = request.session.get(SESSION)
    return (Care(held["api_url"], held["token"]), held) if held else (None, None)


def _service():
    values = site.current()
    care = Care(values["api_url"])
    care.sign_in(values["username"], site.password())
    return care, values


def _uuid(value):
    try:
        return str(uuid.UUID(str(value)))
    except ValueError:
        raise SetupFailed("Choose an entry from the list.") from None


@never_cache
@require_http_methods(["GET", "POST"])
@csrf_protect
def setup(request):
    if not request.user.is_authenticated:
        return HttpResponseRedirect(reverse("console-login") + "?next=" + _url())
    if not operators.installer(request.user):
        return render(
            request,
            "standalone/console/error.html",
            {
                "status": 403,
                "title": "Setup",
                "username": request.user.get_username(),
                "error": "Setup is for installer accounts. Ask your field team.",
            },
            status=403,
        )
    try:
        if request.method == "POST":
            return ACTIONS.get(request.POST.get("action"), _unknown)(request)
        context = _context(request)
    except (SetupFailed, site.SecretUnreadable) as exc:
        if request.method == "POST":
            messages.error(request, str(exc))
            return HttpResponseRedirect(_url(), status=303)
        context = {"error": str(exc)}
    return render(
        request,
        "standalone/console/setup.html",
        {"title": "Setup", "username": request.user.get_username(), **context},
    )


def _unknown(request):
    raise SetupFailed("Choose a setup action.")


def _context(request):
    values = site.current()
    row = site.saved()
    context = {
        "values": values,
        "row": row,
        "configured": site.configured(),
        "console_url": reverse("console-home"),
        "admin": None,
    }
    admin, held = _admin(request)
    if admin:
        try:
            context["facilities"] = admin.facilities(request.GET.get("q", "").strip())
        except SetupFailed:
            request.session.pop(SESSION, None)
            raise SetupFailed(
                "The CARE admin session ended. Sign in to CARE again."
            ) from None
        context.update(admin=held, query=request.GET.get("q", ""))
    if row:
        try:
            care, _ = _service()
            context["locations"] = care.locations(values["facility_id"])
        except (SetupFailed, site.SecretUnreadable) as exc:
            context["location_error"] = str(exc)
        context["selected"] = set(row.location_ids)
        context["password_age"] = (timezone.now() - row.password_changed_at).days
    facility = site.facility_id()
    if facility:
        gateways = Gateway.objects.filter(
            tenant=operators.tenant(), facility_id=facility
        ).order_by("name")
        devices = Device.objects.filter(gateway__in=gateways).select_related("gateway")
        context["gateways"] = gateways
        context["devices"] = [
            {
                "name": d.name,
                "profile": d.profile,
                "status": d.status,
                "gateway": d.gateway.name,
                "connected": d.telemetry.get("connected"),
                "last_result": Receipt.objects.filter(device=d)
                .order_by("-received_at")
                .values_list("received_at", flat=True)
                .first(),
            }
            for d in devices.order_by("name")
        ]
        context["open_issues"] = Issue.objects.filter(
            device__in=devices, open=True
        ).count()
    return context


def care_sign_in(request):
    post = request.POST
    care = Care(post.get("api_url", ""))
    web = Care(post.get("web_url", "")).base  # same origin rules for the staff site
    principal = care.sign_in(post.get("username", "").strip(), post.get("password", ""))
    if principal.get("is_service_account"):
        raise SetupFailed(
            "Sign in with a CARE administrator, not a service account. Lab Connect creates its own."
        )
    request.session[SESSION] = {
        "api_url": care.base,
        "web_url": web,
        "token": care.token,
        "username": principal.get("username", ""),
        "superuser": bool(principal.get("is_superuser")),
    }
    return _done(request, "Signed in to CARE. Choose the facility.")


def choose_facility(request):
    admin, held = _admin(request)
    if not admin:
        raise SetupFailed("Sign in to CARE first.")
    facility = _uuid(request.POST.get("facility"))
    row = site.saved()
    old = site.facility_id()
    changing = old is not None and str(old) != facility
    if changing and request.POST.get("confirm") != "reset":
        raise SetupFailed(
            "Tick the confirmation to move this installation to another facility."
        )
    detail = admin.facility(facility)
    name = str(detail.get("name") or "Laboratory")
    role = admin.ensure_role({"is_superuser": held["superuser"]})
    same_care = row is not None and row.api_url.rstrip("/") == held["api_url"]
    password = None
    if same_care and row.account_id:
        try:
            username, password, account = (
                row.username,
                site.unseal(row.password),
                str(row.account_id),
            )
        except site.SecretUnreadable:
            same_care = False  # the server's secret key changed: start a new account
    if password is None:
        same_care = False
        username, password, account = admin.create_account()
    admin.link(facility, account, role)
    service = Care(held["api_url"])
    service.sign_in(username, password)
    if missing := service.missing(facility):
        raise SetupFailed(
            "The service account is missing these CARE permissions: "
            + ", ".join(missing)
        )
    with transaction.atomic():
        if changing:
            # Machines stay on record but stop: their gateways must enrol for the new facility.
            Gateway.objects.filter(tenant=operators.tenant(), facility_id=old).update(
                revoked=True
            )
        now = timezone.now()
        CareConnection.objects.update_or_create(
            pk=1,
            defaults={
                "api_url": held["api_url"],
                "web_url": held["web_url"],
                "facility_id": facility,
                "facility_name": name,
                "location_ids": [] if changing or not same_care else row.location_ids,
                "username": username,
                "password": site.seal(password),
                "account_id": account,
                "password_changed_at": now
                if not same_care
                else row.password_changed_at,
                "checked_at": now,
                "check_error": "",
                "updated_by": request.user,
            },
        )
    request.session.pop(SESSION, None)
    return _done(
        request,
        f"Connected to {name} as {username}. Now choose the order locations.",
    )


def save_locations(request):
    row = site.saved()
    if not row:
        raise SetupFailed("Choose the facility first.")
    care, values = _service()
    known = {r["id"] for r in care.locations(values["facility_id"])}
    chosen = sorted({_uuid(v) for v in request.POST.getlist("locations")})
    if not chosen or not set(chosen) <= known:
        raise SetupFailed("Choose at least one active location from the list.")
    row.location_ids = chosen
    row.updated_by = request.user
    row.save(update_fields=["location_ids", "updated_by", "updated_at"])
    return _done(request, f"Saved {len(chosen)} order location(s).")


def check(request):
    row = site.saved()
    if not row:
        raise SetupFailed("Choose the facility first.")
    try:
        care, values = _service()
        missing = care.missing(values["facility_id"])
        row.check_error = (
            "Missing CARE permissions: " + ", ".join(missing) if missing else ""
        )
    except (SetupFailed, site.SecretUnreadable) as exc:
        row.check_error = str(exc)
    row.checked_at = timezone.now()
    row.save(update_fields=["checked_at", "check_error"])
    if row.check_error:
        raise SetupFailed(row.check_error)
    return _done(request, "CARE connection works and has every permission it needs.")


def rotate(request):
    with transaction.atomic():
        row = CareConnection.objects.select_for_update().filter(pk=1).first()
        if not row:
            raise SetupFailed("Choose the facility first.")
        care = Care(row.api_url)
        old, fresh = site.unseal(row.password), new_password()
        care.sign_in(row.username, old)
        care.change_password(old, fresh)
        row.password, row.password_changed_at = site.seal(fresh), timezone.now()
        row.updated_by = request.user
        row.save(
            update_fields=[
                "password",
                "password_changed_at",
                "updated_by",
                "updated_at",
            ]
        )
    return _done(request, "Changed the service account password in CARE and here.")


def forget(request):
    request.session.pop(SESSION, None)
    return _done(request)


ACTIONS = {
    "care-sign-in": care_sign_in,
    "choose-facility": choose_facility,
    "locations": save_locations,
    "check": check,
    "rotate": rotate,
    "forget": forget,
}
