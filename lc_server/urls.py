from django.conf import settings
from django.db.models import Max, Q
from django.http import JsonResponse
from django.urls import include, path
from django.views.decorators.http import require_safe

from standalone import console
from standalone.clinical_views import held
from standalone.console_setup import gateway_online
from standalone.models import Device, Issue
from standalone.services import active, silent_minutes
from standalone.tasks import worker_running


@require_safe
def health(request):
    return JsonResponse({"service": "care-lab-connect", "mode": "standalone"})


@require_safe
def status(request):
    facility = settings.LABCONNECT_FACILITY_ID
    devices = Device.objects.filter(
        gateway__tenant=settings.LABCONNECT_TENANT,
        gateway__facility_id=facility,
        gateway__revoked=False,
    ).annotate(last_receipt=Max("receipt__received_at"))
    silent = [
        {"name": d.name, "minutes": minutes}
        for d in devices.order_by("name")
        if (minutes := silent_minutes(d, d.last_receipt)) is not None
    ]
    closed = [
        d.name
        for d in devices.select_related("gateway").order_by("name")
        if d.connection.get("program")
        and d.telemetry.get("program") in {"closed", "missing"}
        and active(d)
        and gateway_online({"last_seen": d.gateway.last_seen})
    ]
    return JsonResponse(
        {
            "worker_running": worker_running(),
            "care_reachable": not Issue.objects.filter(
                # A waiting result counts when CARE, not Lab Connect, is the cause.
                Q(code="work_sync_failed")
                | Q(code="worker_retry", detail__contains="CARE"),
                open=True,
                device__gateway__tenant=settings.LABCONNECT_TENANT,
                device__gateway__facility_id=facility,
            ).exists(),
            "held_samples": held(facility)
            .values("run__accession", "run__device")
            .distinct()
            .count(),
            "silent_devices": silent,
            "closed_programs": closed,
        }
    )


urlpatterns = [
    path("api/labconnect/", include("standalone.urls")),
    path("health/", health),
    path("health/status/", status),
    path("static/standalone/<str:filename>", console.asset, name="console-asset"),
    path(
        "THIRD_PARTY_NOTICES.txt",
        console.asset,
        {"filename": "THIRD_PARTY_NOTICES.txt"},
    ),
    path("", console.home, name="console-home"),
    path("login", console.sign_in, name="console-login"),
    path("login/", console.sign_in),
    path("logout", console.sign_out, name="console-logout"),
    path("logout/", console.sign_out),
    path("facilities/<uuid:facility>", console.facility_page, name="console-facility"),
    path("facilities/<uuid:facility>/", console.facility_page),
]
