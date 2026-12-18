"""Lab Connect's local operator and edge HTTP API. CARE communication is through the clinical adapter."""

import base64
import hashlib
import json
import secrets
from datetime import datetime, timedelta
from datetime import timezone as tz
from uuid import UUID, uuid4

from django.conf import settings
from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.views.decorators.cache import never_cache
from rest_framework.decorators import (
    api_view,
    authentication_classes,
    permission_classes,
)
from rest_framework.exceptions import (
    AuthenticationFailed,
    ValidationError,
)
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response

from labconnect import inputs
from labconnect.protocol import ProtocolError, deidentified_copy, get_profile

from . import activity_config, services
from .care_api import scope_ids, uuid_text
from .models import (
    Assignment,
    Attempt,
    Device,
    Gateway,
    Issue,
    Mapping,
    OrderScope,
    ProfileHold,
    Receipt,
    care_specimens,
    parse_for,
)
from .operators import (
    facility_uuid,
    operator_identifier,
    operator_scope,
    permissions,
    tenant,
)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def encoded(data):
    return base64.b64encode(bytes(data)).decode("ascii")


def validated(cls, request):
    serializer = cls(data=request.data)
    serializer.is_valid(raise_exception=True)
    return serializer.validated_data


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


def new_enrollment(gateway):
    code = secrets.token_urlsafe(32)
    gateway.token_digest = None
    gateway.enrollment_digest = digest(code.encode())
    gateway.enrollment_expires_at = timezone.now() + timedelta(minutes=10)
    gateway.revoked = False
    gateway.save()
    return {
        "gateway_id": gateway.id,
        "credential": code,
        "expires_at": gateway.enrollment_expires_at,
    }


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
            device_data(d)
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
        except ProtocolError:
            item.status = "review"
            Issue.objects.create(
                device=device,
                receipt=item,
                code="commissioning_parse",
                detail="The test receipt does not match the selected profile. Verify the device host mode.",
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
    response = device_request(request, action, gateway)
    # Recheck the exact credential before committing. Remote CARE reads under one
    # instrument's device lock must not hold up another instrument's custody.
    valid = Gateway.objects.filter(
        pk=gateway.pk, token_digest=gateway.token_digest, revoked=False
    ).update(last_seen=timezone.now())
    if not valid:
        raise AuthenticationFailed("Gateway credential changed during this request.")
    return response


def device_request(request, action, gateway):
    if action == "config":
        return Response(update_config(gateway, request))
    data = validated(EDGE_INPUTS[action], request)
    devices = Device.objects.filter(gateway=gateway)
    if action not in {"receipt", "receipt-status"}:
        devices = devices.select_for_update(no_key=True)
    device = get_object_or_404(devices, pk=data["device_id"])
    if action == "receipt":
        return Response(receive(device, data))
    if action == "receipt-status":
        item = get_object_or_404(Receipt, pk=data["receipt_id"], device=device)
        return Response({"receipt_id": item.id, "status": item.status})
    services.expire_attempts(device)
    try:
        if action == "query":
            wire, attempts = services.query(device, data["wire_b64"])
            return Response(
                {
                    "wire_b64": encoded(wire),
                    "deliveries": [
                        {"attempt_id": a.id, "delivery_id": a.delivery_id}
                        for a in attempts
                    ],
                }
            )
        if action == "lease":
            at = services.lease(device)
            return Response(
                {
                    "assignment": {
                        "delivery_id": at.delivery_id,
                        "attempt_id": at.id,
                        "revision": at.revision,
                        "wire_b64": encoded(at.wire),
                    }
                    if at
                    else None
                }
            )
        at = get_object_or_404(
            Attempt.objects.select_for_update(no_key=True),
            pk=data["attempt_id"],
            assignment__device=device,
        )
        if action == "confirm":
            if services.confirm(device, at):
                return Response({"authorized": True, "wire_b64": encoded(at.wire)})
            return Response({"authorized": False})
        services.outcome(
            device,
            at,
            data["outcome"],
            data.get("response_b64") or b"",
            data.get("transmission"),
        )
        return Response({"status": at.status})
    except ProtocolError as exc:
        raise ValidationError(
            "The instrument exchange does not match this profile."
        ) from exc


def current_approvals(device):
    return (
        Mapping.objects.filter(device=device)
        .order_by("direction", "source_code", "specimen_type", "method", "-version")
        .distinct("direction", "source_code", "specimen_type", "method")
    )


def commissioning_view(device):
    if not device.commissioning:
        return {}
    preview = dict(device.commissioning)
    approved = {
        (m.source_code, m.unit, m.specimen_type)
        for m in current_approvals(device)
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


def order_locations(facility, device=None):
    from .clinical import scoped

    try:
        selected, encounters = scope_ids()
    except (OSError, ValueError):
        # A broken env value: show nothing ticked so the operator can save a fix.
        selected, encounters = [], []
    activities = activity_config.bound_summary(device) if device else []
    if device and not (selected and activities):
        return {"warnings": []}
    care = scoped(facility)
    names = {uuid_text(row["id"]): row["name"] for row in care.locations()}
    warnings = []
    if device:
        watched = ", ".join(names.get(i, "an inactive location") for i in selected)
        for activity in activities:
            panel = care.panel_by_slug(activity["slug"]) or {}
            targets = {
                uuid_text(row["id"]): row.get("name", "")
                for row in panel.get("locations") or []
            }
            if targets and not targets.keys() & set(selected):
                warnings.append(
                    f"Orders for {activity['title']} go to "
                    f"{', '.join(sorted(targets.values()))}; this Lab Connect watches "
                    f"{watched}. Results for these orders won’t be picked up."
                )
    return {
        "locations": [
            {"id": key, "name": name, "selected": key in selected}
            for key, name in sorted(names.items(), key=lambda r: r[1].casefold())
        ],
        "encounters": encounters,
        "warnings": warnings,
    }


def save_order_locations(facility, request):
    from .clinical import scoped

    data = validated(inputs.OrderLocations, request)
    locations = sorted({str(x) for x in data["locations"]})
    encounters = sorted({str(x) for x in data["encounters"]})
    if not locations and not encounters:
        raise ValidationError("Choose at least one order location.")
    known = {uuid_text(row["id"]) for row in scoped(facility).locations()}
    if not known.issuperset(locations):
        raise ValidationError("Choose order locations from this CARE facility.")
    gates = Gateway.objects.filter(tenant=tenant(), facility_id=facility, revoked=False)
    if not gates:
        raise ValidationError("Connect a lab PC before choosing order locations.")
    scope, _ = OrderScope.objects.update_or_create(
        tenant=tenant(),
        facility_id=facility,
        defaults={
            "locations": locations,
            "encounters": encounters,
            "changed_by": request.user,
        },
    )
    for gate in gates:
        services.audit(
            gate,
            "order_locations_changed",
            scope.id,
            actor=request.user,
            locations=locations,
            encounters=encounters,
        )
    return {"locations": locations, "encounters": encounters}


def dashboard(request, facility):
    from .clinical import dashboard_clinical_links

    gates = Gateway.objects.filter(tenant=tenant(), facility_id=facility).order_by(
        "name", "id"
    )
    devices = (
        Device.objects.filter(gateway__in=gates)
        .select_related("gateway", "scancursor")
        .order_by("name", "id")
    )
    receipts = Receipt.objects.filter(device__in=devices)
    items = []
    for device in devices:
        records = receipts.filter(device=device).order_by("-received_at")
        pending = records.filter(status="pending")
        oldest = (
            pending.order_by("received_at")
            .values_list("received_at", flat=True)
            .first()
        )
        telemetry = device.telemetry
        activities = activity_config.bound_summary(device)
        if device.gateway.revoked:
            state = "revoked"
        elif device.effective_paused:
            state = "paused"
        elif device.activity_revision is not None and not activities:
            state = "needs_activity"
        elif device.status == "draft":
            state = "commissioning"
        elif device.activity_revision is None:
            state = "legacy"
        else:
            state = "active"
        cursor = getattr(device, "scancursor", None)
        items.append(
            {
                **device_data(device),
                "gateway_id": device.gateway_id,
                "source_paused": device.paused,
                "profile_paused": device.profile_paused,
                "telemetry": telemetry,
                "activities": activities,
                "activity_revision": device.activity_revision,
                "automation": {
                    "state": state,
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
        )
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
    return {
        "demo": getattr(settings, "LABCONNECT_DEMO", False),
        "activity_setup": True,
        "permissions": permissions(request.user, facility),
        "gateways": list(gates.values("id", "name", "last_seen", "revoked")),
        "devices": items,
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
        "receipts": receipt_items,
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
        "clinical_links": dashboard_clinical_links(facility),
    }


def register_device(facility, request):
    data = validated(inputs.DeviceInput, request)
    data.pop("contract_version", None)
    gate = get_object_or_404(
        Gateway.objects.select_for_update(no_key=True),
        pk=data.pop("gateway_id"),
        tenant=tenant(),
        facility_id=facility,
        revoked=False,
    )
    siblings = Device.objects.filter(gateway=gate)
    if siblings.filter(name=data["name"]).exists():
        raise services.Conflict("A device already uses this name.")
    connection = data["connection"]
    identity = "listen" if connection["transport"] == "mllp" else "port"
    if any(s.connection.get(identity) == connection[identity] for s in siblings):
        raise services.Conflict("This local connection already belongs to a device.")
    device = Device.objects.create(gateway=gate, **data)
    services.audit(
        gate,
        "device_bound",
        device.id,
        device=device,
        actor=request.user,
        profile=device.profile,
    )
    return device_data(device)


def scoped_device(facility, pk):
    return get_object_or_404(
        Device.objects.select_for_update(of=("self",), no_key=True).select_related(
            "gateway"
        ),
        pk=pk,
        gateway__tenant=tenant(),
        gateway__facility_id=facility,
    )


def add_mapping(facility, request):
    data = validated(inputs.MappingInput, request)
    device = scoped_device(facility, data.pop("device_id"))
    data.pop("contract_version", None)
    from .clinical import get_definition

    definition = get_definition(device, data["definition_id"])
    if (
        not definition
        or str(definition.get("id")) != str(data["definition_id"])
        or definition.get("status") != "active"
    ):
        raise ValidationError("Select an active definition at the bound CARE facility.")
    if data["coding_system"] != f"urn:ohc:lab-connect:{device.profile}":
        raise ValidationError(
            "The source coding system must identify the bound profile revision."
        )
    if data["method"] != (definition.get("method") or {}).get("code", ""):
        raise ValidationError("The method must match the CARE observation definition.")
    inventory = {
        (a["code"], a["specimen"]): a["unit"]
        for a in get_profile(device.profile)["assays"]
    }
    unit = inventory.get((data["source_code"], data["specimen_type"]))
    if unit is None or data["unit"] != unit:
        raise ValidationError(
            "Check the source assay, specimen type and unit against this profile revision."
        )
    if data["direction"] == "result" and data["unit"] != (
        definition.get("permitted_unit") or {}
    ).get("code", ""):
        raise ValidationError(
            "Check the CARE definition unit. This profile requires an exact unit match."
        )
    prior = (
        Mapping.objects.filter(
            device=device,
            **{
                k: data[k]
                for k in ["direction", "source_code", "specimen_type", "method"]
            },
        )
        .order_by("-version")
        .first()
    )
    expected = data.pop("expected_version", None)
    if expected is not None:
        if (
            prior
            and prior.version == expected + 1
            and all(getattr(prior, field) == value for field, value in data.items())
        ):
            return {"id": prior.id, "version": prior.version}
        if expected != (prior.version if prior else 0):
            raise services.Conflict(
                "Approval changed since this site manifest was prepared."
            )
    if device.activity_revision and activity_config.current_bindings(device).exists():
        raise services.Conflict(
            "This machine uses activity approvals. Review its selected activities to update mappings."
        )
    record = Mapping.objects.create(
        device=device,
        approved_by=request.user,
        version=prior.version + 1 if prior else 1,
        **data,
    )
    services.audit(
        device.gateway,
        "mapping_approved",
        record.id,
        device=device,
        actor=request.user,
        version=record.version,
    )
    return {"id": record.id, "version": record.version}


def commission(device, request):
    data = validated(inputs.CommissionInput, request)
    receipt = get_object_or_404(
        Receipt,
        device=device,
        profile=device.profile,
        pk=data["receipt_id"],
        status="commissioning",
    )
    preview = receipt.metadata["preview"]
    if not data["connection_ok"] or preview["accession"] != data["barcode"]:
        raise ValidationError(
            "Use the scanned barcode from the test receipt and confirm the connection."
        )
    # Test runs add up, so a chemistry panel can be commissioned one activity at a time.
    prior = device.commissioning if device.commissioning.get("receipt_ids") else {}
    analytes = {(a["code"], a["specimen"]): a for a in prior.get("analytes", [])}
    for v in preview["analytes"]:
        analytes[(v["code"], preview["specimen_type"])] = {
            **{k: v[k] for k in ["code", "value", "unit"]},
            "specimen": preview["specimen_type"],
            "receipt_id": str(receipt.id),
        }
    receipt_ids = [r for r in prior.get("receipt_ids", []) if r != str(receipt.id)]
    receipt_ids.append(str(receipt.id))
    wires = dict(
        Receipt.objects.filter(device=device, pk__in=receipt_ids).values_list(
            "id", "wire"
        )
    )
    trace = hashlib.sha256()
    for rid in receipt_ids:
        trace.update(bytes(wires[UUID(rid)]))
    device.commissioning = {
        "receipt_id": str(receipt.id),
        "receipt_ids": receipt_ids,
        "trace_sha256": trace.hexdigest(),
        "barcode": data["barcode"],
        "connection_ok": True,
        "specimen_type": preview["specimen_type"],
        "analytes": sorted(analytes.values(), key=lambda a: (a["specimen"], a["code"])),
        "tested_at": timezone.now().isoformat(),
        "tested_by": str(operator_identifier(request.user)),
    }
    device.save(update_fields=["commissioning"])
    services.audit(
        device.gateway,
        "commissioning_test",
        receipt.id,
        device=device,
        actor=request.user,
    )
    return commissioning_view(device)


def test_copy(facility, request, pk):
    """Replay a stored message, de-identified, to a CARE test sample the operator typed."""
    from .clinical import may_post, resolve_accession

    sample_id = validated(inputs.TestCopyInput, request)["sample_id"]
    source = get_object_or_404(
        Receipt,
        pk=pk,
        device__gateway__facility_id=facility,
        device__gateway__tenant=tenant(),
    )
    device = scoped_device(facility, source.device_id)
    if not may_post(device, test_copy=True) or device.gateway.revoked:
        raise services.Conflict(
            "This analyzer is paused, so test copies can’t be sent."
        )
    sent = datetime.now(tz(timedelta(hours=5, minutes=30))).strftime("%Y%m%d%H%M%S")
    try:
        wire = deidentified_copy(
            device.profile,
            bytes(source.wire),
            sample_id,
            "LC" + secrets.token_hex(8),
            sent,
        )
    except ProtocolError as exc:
        raise ValidationError(
            "A test copy is not supported for this analyzer."
            if str(exc) == "test_copy_unsupported"
            else "This message can’t be sent as a test copy. Choose a patient sample result."
        ) from exc
    if not resolve_accession(device, sample_id):
        raise ValidationError(
            "This sample ID is not a collected sample at this facility in CARE."
        )
    copy = Receipt.objects.create(
        device=device,
        profile=device.profile,
        edge_id=uuid4(),
        wire=wire,
        digest=digest(wire),
        captured_at=timezone.now(),
        metadata={
            "test_copy": True,
            "source_receipt": str(source.id),
            "operator": str(operator_identifier(request.user)),
        },
    )
    services.audit(
        device.gateway,
        "test_copy_sent",
        copy.id,
        device=device,
        actor=request.user,
        source_receipt=str(source.id),
        sample_id=sample_id,
    )
    return {"receipt_id": copy.id, "status": copy.status}


def activate(device, request):
    data = validated(inputs.ActivateInput, request)
    level = data["level"]
    verified = commissioning_view(device)
    if device.activity_revision is not None:
        bindings = list(activity_config.current_bindings(device))
        if not bindings:
            raise ValidationError(
                "Select this machine’s CARE activities and approve their assays before activation."
            )
        if not activity_config.covered_by_test(verified, (b.assays for b in bindings)):
            raise ValidationError(
                "Record a test receipt that includes the selected assays, units and specimen."
            )
    else:
        if (
            not verified
            or not verified["analytes"]
            or any(not a["mapped"] for a in verified["analytes"])
        ):
            raise ValidationError(
                "Test a labelled tube and approve every result code in its preview."
            )
        if {"query", "push"}.intersection(device.capabilities):
            approved = {
                (m.source_code, m.specimen_type)
                for m in current_approvals(device)
                if m.direction == "order"
            }
            if any(
                (a["code"], verified["specimen_type"]) not in approved
                for a in verified["analytes"]
            ):
                raise ValidationError("Approve order codes for the tested assays.")
    if level == "simulated" and not getattr(settings, "LABCONNECT_DEMO", False):
        raise ValidationError(
            "Simulated activation requires the synthetic CARE demo environment."
        )
    profile = get_profile(device.profile)
    if any(
        profile["capabilities"][c]["evidence"] == "draft" for c in device.capabilities
    ):
        raise ValidationError(
            "Complete software qualification for every selected direction before activation."
        )
    if level == "bench_verified":
        if any(
            profile["capabilities"][c]["evidence"] != "bench-verified"
            for c in device.capabilities
        ):
            raise ValidationError(
                "This profile has no bench qualification for the selected directions."
            )
        signed = inputs.BenchEvidence(
            data=data.get("evidence", {}),
            context={
                "profile": profile,
                "directions": device.capabilities,
                "approver_id": operator_identifier(request.user),
            },
        )
        signed.is_valid(raise_exception=True)
        data["evidence"] = signed.data
    device.clinical_user = request.user
    device.status = level
    device.save(update_fields=["status", "clinical_user"])
    services.audit(
        device.gateway,
        "activated",
        device.id,
        device=device,
        actor=request.user,
        level=level,
        evidence=data.get("evidence", {}),
    )
    return device_data(device)


def edit_connection(facility, device, request):
    data = validated(inputs.ConnectionEdit, request)
    connection = {**device.connection, **data["connection"]}
    if "push_address" in connection and "peer_ip" in data["connection"]:
        # The push destination is the analyzer itself, so it follows the peer address.
        port = connection["push_address"].rpartition(":")[2]
        connection["push_address"] = f"{data['connection']['peer_ip']}:{port}"
    inputs.DeviceInput(
        data={
            "gateway_id": str(device.gateway_id),
            "name": device.name,
            "profile": device.profile,
            "mode": device.mode,
            "capabilities": device.capabilities,
            "connection": connection,
        }
    ).is_valid(raise_exception=True)
    identity = "listen" if connection["transport"] == "mllp" else "port"
    if any(
        s.connection.get(identity) == connection[identity]
        for s in Device.objects.filter(gateway=device.gateway).exclude(pk=device.pk)
    ):
        raise services.Conflict("This local connection already belongs to a device.")
    before = device.connection
    device.connection = connection
    device.save(update_fields=["connection"])
    services.audit(
        device.gateway,
        "connection_changed",
        device.id,
        device=device,
        actor=request.user,
        before=before,
        after=connection,
    )
    return device_data(device)


def work_action(facility, request, action, pk, details):
    from .clinical import sync_device

    stub = get_object_or_404(
        Assignment,
        pk=pk,
        device__gateway__facility_id=facility,
        device__gateway__tenant=tenant(),
    )
    device = scoped_device(facility, stub.device_id)
    sync_device(device, accession=stub.accession)
    item = Assignment.objects.select_for_update(no_key=True).get(pk=pk)
    if not services.active(device) or not services.eligible_now(item):
        raise services.Conflict("Check instrument activation and order freshness.")
    if action == "send":
        if item.status != "available" or "push" not in device.capabilities:
            raise services.Conflict(
                "Only an available order on a push-capable device can be queued."
            )
        item.mode = "push"
        item.save(update_fields=["mode"])
    else:
        if (
            item.status not in {"completed", "reconciled", "rejected"}
            or not item.assays
        ):
            raise services.Conflict(
                "Resolve the previous run before ordering a repeat."
            )
        if (
            item.parent_id
            or Assignment.objects.filter(parent=item)
            .exclude(status__in=["completed", "reconciled", "rejected", "canceled"])
            .exists()
        ):
            raise services.Conflict(
                "An existing repeat must be completed or reconciled first."
            )
        item = Assignment.objects.create(
            device=device,
            parent=item,
            mode=item.mode,
            accession=item.accession,
            service_request_id=item.service_request_id,
            specimen_id=item.specimen_id,
            assays=item.assays,
        )
        services.save_revision(item, True)
    services.audit(
        device.gateway,
        action,
        item.id,
        device=device,
        actor=request.user,
        revision=item.revision,
        **details,
    )
    return {"id": item.id, "status": item.status, "mode": item.mode}


ACCESS = {
    "dashboard": "read",
    "definitions": "approve",
    "activities": "approve",
    "activity-preview": "approve",
    "activity-approve": "approve",
    "enroll": "manage",
    "rotate": "manage",
    "revoke": "manage",
    "devices": "manage",
    "mappings": "approve",
    "commission": "review",
    "activate": "approve",
    "pause": "manage",
    "connection": "manage",
    "profile-pause": "manage",
    "send": "review",
    "rerun": "review",
    "resolve": "review",
    "refresh": "review",
    "raw": "approve",
    "test-copy": "review",
    "locations": "read",
    "order-locations": "manage",
}


@never_cache
@api_view(["POST", "GET"])
@permission_classes([IsAuthenticated])
@transaction.atomic
def operator(request, facility_id, action, pk=None, profile=None):
    from rest_framework.exceptions import MethodNotAllowed

    if request.method != (
        "GET"
        if action in {"dashboard", "raw", "definitions", "activities", "locations"}
        else "POST"
    ):
        raise MethodNotAllowed(request.method)
    facility = operator_scope(request, facility_id, ACCESS[action])
    if action == "activities":
        return Response(
            {
                "results": activity_config.get_activities(
                    facility, request.query_params.get("title", "")[:160]
                )
            }
        )
    if action in {"activity-preview", "activity-approve"}:
        if action == "activity-approve":
            activity_config.ownership_lock(tenant(), facility)
        device = scoped_device(facility, pk)
        if action == "activity-preview":
            return Response(
                activity_config.preview(
                    device,
                    validated(activity_config.SelectionInput, request),
                    request.user,
                )
            )
        return Response(
            activity_config.approve(
                device, validated(activity_config.ApprovalInput, request), request.user
            )
        )
    if action == "definitions":
        from .clinical import list_definitions

        return Response(
            {
                "results": list_definitions(
                    facility, request.query_params.get("title", "")[:160]
                )
            }
        )
    if action == "dashboard":
        return Response(dashboard(request, facility))
    if action == "locations":
        machine = request.query_params.get("machine")
        device = scoped_device(facility, machine) if machine else None
        return Response(order_locations(facility, device))
    if action == "order-locations":
        return Response(save_order_locations(facility, request))
    if action == "profile-pause":
        data = validated(inputs.PauseInput, request)
        try:
            get_profile(profile)
        except ProtocolError as exc:
            raise ValidationError("Unknown profile revision.") from exc
        # Serialize this facility's toggles and any in-flight first-send confirmations.
        devices = list(
            Device.objects.select_for_update(no_key=True, of=("self",))
            .select_related("gateway")
            .filter(
                gateway__facility_id=facility, gateway__tenant=tenant(), profile=profile
            )
            .order_by("id")
        )
        hold, _ = ProfileHold.objects.update_or_create(
            facility_id=facility,
            tenant=tenant(),
            profile=profile,
            defaults={"paused": data["paused"], "changed_by": request.user},
        )
        for device in devices:
            services.audit(
                device.gateway,
                "profile_pause_changed",
                hold.id,
                device=device,
                actor=request.user,
                profile=profile,
                paused=hold.paused,
            )
        return Response({"profile": profile, "paused": hold.paused})
    if action == "enroll":
        data = validated(inputs.GatewayName, request)
        gate = Gateway.objects.create(
            tenant=tenant(), facility_id=facility, name=data["name"]
        )
        services.audit(gate, "enrollment_created", gate.id, actor=request.user)
        return Response(new_enrollment(gate))
    if action in {"rotate", "revoke"}:
        activity_config.ownership_lock(tenant(), facility)
        validated(inputs.Empty, request)
        gate = get_object_or_404(
            Gateway.objects.select_for_update(no_key=True),
            pk=pk,
            tenant=tenant(),
            facility_id=facility,
        )
        services.audit(gate, "credential_" + action, gate.id, actor=request.user)
        if action == "rotate":
            activity_config.rotate_allowed(gate)
            return Response(new_enrollment(gate))
        gate.revoked = True
        gate.token_digest = gate.enrollment_digest = None
        gate.save()
        return Response({"revoked": True})
    if action == "devices":
        return Response(register_device(facility, request))
    if action == "mappings":
        return Response(add_mapping(facility, request))
    if action == "raw":
        item = get_object_or_404(
            Receipt,
            pk=pk,
            device__gateway__facility_id=facility,
            device__gateway__tenant=tenant(),
        )
        services.audit(
            item.device.gateway,
            "raw_evidence_read",
            item.id,
            actor=request.user,
            device=item.device,
        )
        response = Response(
            {
                "receipt_id": item.id,
                "wire_b64": encoded(item.wire),
                "profile": item.profile,
                "digest": item.digest,
            }
        )
        response["Cache-Control"] = "private, no-store"
        return response
    if action == "test-copy":
        return Response(test_copy(facility, request, pk))
    if action == "refresh":
        from .clinical import sync_device

        validated(inputs.Empty, request)
        for device in Device.objects.filter(
            gateway__tenant=tenant(),
            gateway__facility_id=facility,
            gateway__revoked=False,
        ).order_by("id"):
            if services.active(device):
                sync_device(device)
        return Response({"refreshed": True})
    if action in {"send", "rerun"}:
        data = validated(inputs.Reason if action == "rerun" else inputs.Empty, request)
        details = {"reason": data["reason"]} if action == "rerun" else {}
        return Response(work_action(facility, request, action, pk, details))
    if action == "resolve":
        data = validated(inputs.Resolution, request)
        issue = get_object_or_404(
            Issue,
            pk=pk,
            device__gateway__tenant=tenant(),
            device__gateway__facility_id=facility,
        )
        device = scoped_device(facility, issue.device_id)
        issue = Issue.objects.select_for_update(no_key=True).get(pk=issue.pk)
        if not issue.open:
            raise services.Conflict("This case has already been resolved.")
        if issue.assignment_id:
            item = Assignment.objects.select_for_update(no_key=True).get(
                pk=issue.assignment_id
            )
            if item.status in {"unknown", "reconciliation", "rejected"}:
                if data["disposition"] == "reviewed":
                    raise ValidationError(
                        "Confirm the bench outcome before closing an uncertain delivery."
                    )
                item.status = "reconciled"
                item.evidence = {
                    **item.evidence,
                    "confirmed_disposition": data["disposition"],
                }
                item.save(update_fields=["status", "evidence"])
        issue.resolved_by = request.user
        issue.open = False
        issue.resolution = data["reason"]
        issue.save()
        services.audit(
            device.gateway,
            "issue_resolved",
            issue.id,
            device=device,
            actor=request.user,
            disposition=data["disposition"],
            reason=data["reason"],
        )
        return Response({"open": False})
    device = scoped_device(facility, pk)
    if action == "commission":
        return Response(commission(device, request))
    if action == "activate":
        return Response(activate(device, request))
    if action == "connection":
        return Response(edit_connection(facility, device, request))
    data = validated(inputs.PauseInput, request)
    device.paused = data["paused"]
    device.save(update_fields=["paused"])
    services.audit(
        device.gateway,
        "pause_changed",
        device.id,
        device=device,
        actor=request.user,
        paused=device.paused,
    )
    return Response(device_data(device))
