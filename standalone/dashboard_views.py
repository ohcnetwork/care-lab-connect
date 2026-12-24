"""The dashboard the console and API clients read on every page."""

from django.conf import settings
from rest_framework.response import Response

from . import activity_config, clinical
from .http import operation
from .models import Assignment, Device, Gateway, Issue, Mapping, Receipt, care_specimens
from .operators import permissions, tenant


def device_data(d):
    return {
        "id": d.id,
        "name": d.name,
        "profile": d.profile,
        "mode": d.mode,
        "capabilities": d.capabilities,
        "connection": d.connection,
        "paused": d.effective_paused,
        "status": d.status,
    }


def commissioning_view(device):
    if not device.commissioning:
        return {}
    preview = dict(device.commissioning)
    approved = {
        (m.source_code, m.unit, m.specimen_type)
        for m in activity_config.current_approvals(device)
        if m.direction == "result"
    }
    machine_code = {care: own for own, care in care_specimens(device).items()}
    preview["analytes"] = [
        {
            **a,
            "source_specimen": machine_code.get(
                a.get("specimen", preview["specimen_type"]),
                a.get("specimen", preview["specimen_type"]),
            ),
            "mapped": (
                a["code"],
                a["unit"],
                a.get("specimen", preview["specimen_type"]),
            )
            in approved,
        }
        for a in preview["analytes"]
    ]
    return preview


def automation_state(device, activities):
    if device.gateway.revoked:
        return "revoked"
    if device.effective_paused:
        return "paused"
    if device.activity_revision is not None and not activities:
        return "needs_activity"
    if device.status == "draft":
        return "commissioning"
    if device.activity_revision is None:
        return "legacy"
    return "active"


def machine_row(device):
    records = Receipt.objects.filter(device=device).order_by("-received_at")
    pending = records.filter(status="pending")
    oldest = (
        pending.order_by("received_at").values_list("received_at", flat=True).first()
    )
    telemetry = device.telemetry
    activities = activity_config.bound_summary(device)
    cursor = getattr(device, "scancursor", None)
    return {
        **device_data(device),
        "gateway_id": device.gateway_id,
        "source_paused": device.paused,
        "profile_paused": device.profile_paused,
        "telemetry": telemetry,
        "activities": activities,
        "activity_revision": device.activity_revision,
        "automation": {
            "state": automation_state(device, activities),
            "mode": device.mode,
            "last_full_sync_at": cursor.completed_at if cursor else None,
        },
        "commissioning": commissioning_view(device),
        "last_receipt": records.values_list("received_at", flat=True).first(),
        "queue_depth": pending.count() + int(telemetry.get("queue_depth", 0)),
        "oldest_pending": min(
            filter(
                None,
                [
                    oldest.isoformat() if oldest else None,
                    telemetry.get("oldest_pending_at"),
                ],
            ),
            default=None,
        ),
    }


def receipt_rows(receipts):
    receipt_items = []
    recent = list(receipts.defer("wire").order_by("-received_at")[:100])
    # Set-up samples stay listed after go-live: step 4 sends test copies of them.
    recent += (
        receipts.defer("wire")
        .filter(status="commissioning")
        .exclude(pk__in=[r.pk for r in recent])
    )
    for r in recent:
        rec = {
            "id": r.id,
            "device_id": r.device_id,
            "status": r.status,
            "received_at": r.received_at,
        }
        if r.status == "commissioning":
            rec["accession"] = r.metadata.get("preview", {}).get("accession")
        receipt_items.append(rec)
    return receipt_items


@operation("GET", "read")
def dashboard(request, facility):
    gates = Gateway.objects.filter(tenant=tenant(), facility_id=facility).order_by(
        "name", "id"
    )
    devices = (
        Device.objects.filter(gateway__in=gates)
        .select_related("gateway", "scancursor")
        .order_by("name", "id")
    )
    receipts = Receipt.objects.filter(device__in=devices)
    return Response(
        {
            "demo": getattr(settings, "LABCONNECT_DEMO", False),
            "activity_setup": True,
            "permissions": permissions(request.user, facility),
            "gateways": list(gates.values("id", "name", "last_seen", "revoked")),
            "devices": [machine_row(d) for d in devices],
            "mappings": list(
                Mapping.objects.filter(device__in=devices)
                .order_by("-created_at")
                .values(
                    "id",
                    "device_id",
                    "direction",
                    "source_code",
                    "definition_id",
                    "unit",
                    "specimen_type",
                    "method",
                    "coding_system",
                    "version",
                )[:150]
            ),
            "assignments": list(
                Assignment.objects.filter(device__in=devices)
                .order_by("-created_at")
                .values(
                    "id",
                    "device_id",
                    "accession",
                    "status",
                    "revision",
                    "assays",
                    "mode",
                    "service_request_id",
                    "specimen_id",
                    "delivery_id",
                )[:100]
            ),
            "receipts": receipt_rows(receipts),
            "exceptions": list(
                Issue.objects.filter(device__in=devices)
                .order_by("-open", "-created_at")
                .values(
                    "id",
                    "device_id",
                    "code",
                    "detail",
                    "open",
                    "assignment_id",
                    "receipt_id",
                )[:100]
            ),
            "clinical_links": clinical.dashboard_clinical_links(facility),
        }
    )
