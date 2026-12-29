"""The gateway's HTTP API. Every route but enroll needs a gateway credential."""

import json
import secrets

from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.views.decorators.cache import never_cache
from rest_framework.decorators import (
    api_view,
    authentication_classes,
    permission_classes,
)
from rest_framework.exceptions import AuthenticationFailed, ValidationError
from rest_framework.permissions import AllowAny
from rest_framework.response import Response

from labconnect import inputs
from labconnect.protocol import ProtocolError, get_profile

from . import services
from .dashboard_views import device_data
from .http import digest, encoded, validated
from .models import Attempt, Device, Gateway, Issue, Receipt, parse_for, parse_problem
from .operators import facility_uuid, tenant


def gateway_scope(request):
    header = request.headers.get("Authorization", "")
    if not header.startswith("Bearer ") or len(header) > 320:
        raise AuthenticationFailed("Gateway credential required.")
    gateway = Gateway.objects.filter(
        tenant=tenant(),
        facility_id=facility_uuid(),
        revoked=False,
        token_digest=digest(header[7:].encode()),
    ).first()
    if not gateway:
        raise AuthenticationFailed("Invalid gateway credential.")
    return gateway


def issue_credential(request):
    data = validated(inputs.Enrollment, request)
    gateway = (
        Gateway.objects.select_for_update(no_key=True)
        .filter(
            tenant=tenant(),
            facility_id=facility_uuid(),
            revoked=False,
            enrollment_digest=digest(data["credential"].encode()),
            enrollment_expires_at__gt=timezone.now(),
        )
        .first()
    )
    if not gateway:
        raise AuthenticationFailed("Enrollment expired or already used.")
    token = secrets.token_urlsafe(48)
    gateway.token_digest = digest(token.encode())
    gateway.enrollment_digest = gateway.enrollment_expires_at = None
    gateway.last_seen = timezone.now()
    gateway.save()
    services.audit(gateway, "enrolled", gateway.id)
    return {"gateway_id": gateway.id, "token": token, "contract_version": 1}


def update_config(gateway, request):
    data = validated(inputs.ConfigInput, request)
    for record in sorted(data.get("devices", []), key=lambda record: record["id"]):
        device_id = record.pop("id")
        state = {
            k: v.isoformat() if hasattr(v, "isoformat") else v
            for k, v in record.items()
        }
        Device.objects.filter(gateway=gateway, pk=device_id).update(telemetry=state)
    return {
        "contract_version": 1,
        "devices": [
            {**device_data(d), "gateway": get_profile(d.profile).get("gateway", {})}
            for d in Device.objects.filter(gateway=gateway).order_by("id")
        ],
    }


def receive(device, data):
    raw = data["wire_b64"]
    if data["profile"] != device.profile or digest(raw) != data["digest"]:
        raise ValidationError("Profile revision or integrity hash does not match.")
    meta = data.get("metadata", {})
    if {
        "preview",
        "retry_at",
        "processing_failures",
        "edge_envelope_hash",
        "test_copy",
    }.intersection(meta):
        raise ValidationError("Protocol metadata contains reserved fields.")
    envelope_hash = digest(
        json.dumps(meta, sort_keys=True, separators=(",", ":")).encode()
    )
    meta = {**meta, "edge_envelope_hash": envelope_hash}
    if len(str(meta)) > 12000:
        raise ValidationError("Protocol metadata exceeds the envelope limit.")
    item, created = Receipt.objects.get_or_create(
        device=device,
        edge_id=data["edge_id"],
        defaults={
            "profile": device.profile,
            "captured_at": data["captured_at"],
            "digest": data["digest"],
            "wire": raw,
            "metadata": meta,
        },
    )
    if not created and (
        item.digest != data["digest"]
        or item.profile != data["profile"]
        or item.captured_at != data["captured_at"]
        or item.metadata.get("edge_envelope_hash") != envelope_hash
    ):
        raise services.Conflict(
            "Custody identity was replayed with different evidence."
        )
    if created and (device.status == "draft" or meta.get("commissioning") is True):
        try:
            preview = parse_for(device, device.profile, raw)
            item.metadata = {**meta, "preview": preview}
            item.status = "commissioning"
            # Its settings can be read now, so earlier unreadable tests are settled.
            Issue.objects.filter(
                device=device, code="commissioning_parse", open=True
            ).update(open=False, resolution="A later test result was read.")
        except ProtocolError as exc:
            item.status = "review"
            Issue.objects.create(
                device=device,
                receipt=item,
                code="commissioning_parse",
                detail=parse_problem(
                    raw,
                    exc,
                    "The result was cut short or is not in the format this analyzer model sends. Check the LIS settings on the analyzer. If step 2 shows the wrong model, add the analyzer again with the right one.",
                ),
            )
        item.save(update_fields=["metadata", "status"])
    return {"receipt_id": item.id, "status": item.status}


EDGE_INPUTS = {
    "query": inputs.QueryInput,
    "receipt": inputs.ReceiptInput,
    "lease": inputs.EdgeDevice,
    "confirm": inputs.AttemptInput,
    "outcome": inputs.OutcomeInput,
    "receipt-status": inputs.ReceiptStatus,
}


def receipt_status(device, data):
    item = get_object_or_404(Receipt, pk=data["receipt_id"], device=device)
    return {"receipt_id": item.id, "status": item.status}


def query(device, data):
    wire, attempts = services.query(device, data["wire_b64"])
    return {
        "wire_b64": encoded(wire),
        "deliveries": [
            {"attempt_id": a.id, "delivery_id": a.delivery_id} for a in attempts
        ],
    }


def lease(device, data):
    at = services.lease(device)
    if not at:
        return {"assignment": None}
    return {
        "assignment": {
            "delivery_id": at.delivery_id,
            "attempt_id": at.id,
            "revision": at.revision,
            "wire_b64": encoded(at.wire),
        }
    }


def locked_attempt(device, data):
    return get_object_or_404(
        Attempt.objects.select_for_update(no_key=True),
        pk=data["attempt_id"],
        assignment__device=device,
    )


def confirm(device, data):
    at = locked_attempt(device, data)
    if services.confirm(device, at):
        return {"authorized": True, "wire_b64": encoded(at.wire)}
    return {"authorized": False}


def outcome(device, data):
    at = locked_attempt(device, data)
    services.outcome(
        device,
        at,
        data["outcome"],
        data.get("response_b64") or b"",
        data.get("transmission"),
    )
    return {"status": at.status}


CUSTODY = {"receipt": receive, "receipt-status": receipt_status}
DELIVERY = {"query": query, "lease": lease, "confirm": confirm, "outcome": outcome}


def device_request(request, action, gateway):
    if action == "config":
        return update_config(gateway, request)
    data = validated(EDGE_INPUTS[action], request)
    devices = Device.objects.filter(gateway=gateway)
    if action in CUSTODY:
        # Custody never waits for the device lock, which a CARE read can hold.
        return CUSTODY[action](get_object_or_404(devices, pk=data["device_id"]), data)
    device = get_object_or_404(
        devices.select_for_update(no_key=True), pk=data["device_id"]
    )
    services.expire_attempts(device)
    try:
        return DELIVERY[action](device, data)
    except ProtocolError as exc:
        raise ValidationError(
            "The instrument exchange does not match this profile."
        ) from exc


@never_cache
@api_view(["POST"])
@authentication_classes([])
@permission_classes([AllowAny])
@transaction.atomic
def edge(request, action):
    if request.headers.get("X-LabConnect-Version", "1") != "1":
        raise ValidationError(
            "Unsupported gateway contract version. Upgrade the gateway before retrying."
        )
    if action == "enroll":
        return Response(issue_credential(request))
    gateway = gateway_scope(request)
    response = Response(device_request(request, action, gateway))
    # Recheck the exact credential before committing. Remote CARE reads under one
    # instrument's device lock must not hold up another instrument's custody.
    valid = Gateway.objects.filter(
        pk=gateway.pk, token_digest=gateway.token_digest, revoked=False
    ).update(last_seen=timezone.now())
    if not valid:
        raise AuthenticationFailed("Gateway credential changed during this request.")
    return response
