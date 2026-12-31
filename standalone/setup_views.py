"""Operator routes that connect lab PCs and set analyzers up."""

import secrets
from datetime import timedelta
from uuid import UUID

from django.conf import settings
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import serializers
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response

from labconnect import inputs
from labconnect.protocol import ProtocolError, get_profile

from . import activity_config, clinical, services
from .care_api import scope_ids, uuid_text
from .dashboard_views import commissioning_view, device_data
from .http import audit_device, digest, locked_device, operation, validated
from .models import Device, Gateway, OrderScope, ProfileHold, Receipt, readable
from .operators import operator_identifier, tenant

PORT_TAKEN = (
    "Another analyzer on this lab PC already uses this port. Choose a different port "
    "and set the same one on the analyzer."
)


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


@operation("POST", "manage")
def enroll(request, facility):
    data = validated(inputs.GatewayName, request)
    gate = Gateway.objects.create(
        tenant=tenant(), facility_id=facility, name=data["name"]
    )
    services.audit(gate, "enrollment_created", gate.id, actor=request.user)
    return Response(new_enrollment(gate))


def locked_gateway(request, facility, pk):
    activity_config.ownership_lock(tenant(), facility)
    validated(inputs.Empty, request)
    return get_object_or_404(
        Gateway.objects.select_for_update(no_key=True),
        pk=pk,
        tenant=tenant(),
        facility_id=facility,
    )


@operation("POST", "manage")
def rotate(request, facility, pk):
    gate = locked_gateway(request, facility, pk)
    services.audit(gate, "credential_rotate", gate.id, actor=request.user)
    activity_config.rotate_allowed(gate)
    return Response(new_enrollment(gate))


@operation("POST", "manage")
def revoke(request, facility, pk):
    gate = locked_gateway(request, facility, pk)
    services.audit(gate, "credential_revoke", gate.id, actor=request.user)
    gate.revoked = True
    gate.token_digest = gate.enrollment_digest = None
    gate.save()
    return Response({"revoked": True})


@operation("POST", "manage")
def register_device(request, facility):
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
        raise services.Conflict(
            "Another analyzer on this lab PC already has this name. Choose a different name."
        )
    connection = data["connection"]
    identity = "port" if connection["transport"] == "astm-serial" else "listen"
    if any(s.connection.get(identity) == connection[identity] for s in siblings):
        raise services.Conflict(PORT_TAKEN)
    device = Device.objects.create(gateway=gate, **data)
    audit_device(request, device, "device_bound", device.id, profile=device.profile)
    return Response(device_data(device))


@operation("POST", "review")
def commission(request, facility, pk):
    device = locked_device(facility, pk)
    data = validated(inputs.CommissionInput, request)
    receipt = get_object_or_404(
        Receipt, device=device, profile=device.profile, pk=data["receipt_id"]
    )
    preview = readable(device, receipt)
    if not preview:
        raise ValidationError("This analyzer’s settings can’t read that result.")
    if preview["accession"] != data["barcode"]:
        raise ValidationError(
            f"The barcode you entered ({data['barcode']}) is not the sample ID on the "
            f"result you chose ({preview['accession']}). Check the tube, then choose "
            "its result or enter the barcode again."
        )
    if not data["connection_ok"]:
        raise ValidationError("Confirm that you ran this sample on this analyzer.")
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
    device.commissioning = {
        "receipt_id": str(receipt.id),
        "receipt_ids": receipt_ids,
        "trace_sha256": digest(b"".join(wires[UUID(rid)] for rid in receipt_ids)),
        "barcode": data["barcode"],
        "connection_ok": True,
        "specimen_type": preview["specimen_type"],
        "analytes": sorted(analytes.values(), key=lambda a: (a["specimen"], a["code"])),
        "tested_at": timezone.now().isoformat(),
        "tested_by": str(operator_identifier(request.user)),
    }
    device.save(update_fields=["commissioning"])
    audit_device(request, device, "commissioning_test", receipt.id)
    return Response(commissioning_view(device))


def can_go_live(profile, capability, demo):
    """Whether this direction is proven enough: on a real analyzer, or by simulator in a demo."""
    evidence = get_profile(profile)["capabilities"][capability]["evidence"]
    return evidence == "bench-verified" or (demo and evidence != "draft")


def go_live_blockers(device, level):
    """Why this analyzer can't go live at this level, in words the operator can act on.

    Each blocker is {"text"}, plus "expects" (what CARE expects) for an untested match.
    """
    bindings = list(activity_config.current_bindings(device))
    if not bindings:
        return [
            {"text": "No CARE tests are saved yet: choose and save them in step 3."}
        ]
    expects = activity_config.expectations(bindings)
    blockers = []
    untested = set(expects) - activity_config.tested_in(device.commissioning)
    came_in = {a["code"]: a["unit"] for a in device.commissioning.get("analytes", [])}
    for code, unit, specimen in sorted(untested):
        care = expects[code, unit, specimen]
        names = ", ".join(f"CARE {e.get('title', e['activity'])}" for e in care)
        if came_in.get(code, unit) != unit:
            text = (
                f"{code} came in {came_in[code] or 'no unit'}, but {names} needs {unit}. "
                f"Set {code} to {unit} on the analyzer, then check a new test sample in step 4."
            )
        else:
            text = (
                f"No checked test sample has {code} ({unit}, {specimen}), matched to {names}. "
                "Check one that has it in step 4. If this analyzer never runs it, "
                "choose Not from this machine in step 3."
            )
        blockers.append({"text": text, "expects": care})
    texts = []
    if not expects:
        texts.append(
            "Every CARE test is set to Not from this machine: match at least one "
            "to an analyzer test in step 3."
        )
    if level == "simulated" and not getattr(settings, "LABCONNECT_DEMO", False):
        texts.append(
            "Simulated activation requires the synthetic CARE demo environment."
        )
    if not all(
        can_go_live(device.profile, c, demo=level == "simulated")
        for c in device.capabilities
    ):
        texts.append(
            "Lab Connect can’t go live with this analyzer model and workflow yet, and "
            "nothing on this screen changes that. Keep entering its results in CARE by "
            "hand and tell Lab Connect support."
        )
    return blockers + [{"text": t} for t in texts]


@operation("POST", "approve")
def activate(request, facility, pk):
    device = locked_device(facility, pk)
    data = validated(inputs.ActivateInput, request)
    level = data["level"]
    blockers = go_live_blockers(device, level)
    if blockers:
        raise ValidationError([b["text"] for b in blockers])
    profile = get_profile(device.profile)
    if level == "bench_verified":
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
    audit_device(
        request,
        device,
        "activated",
        device.id,
        level=level,
        evidence=data.get("evidence", {}),
    )
    return Response(device_data(device))


@operation("POST", "manage")
def edit_connection(request, facility, pk):
    device = locked_device(facility, pk)
    data = validated(inputs.ConnectionEdit, request)
    connection = {**device.connection, **data["connection"]}
    if connection.get("program") == "":
        del connection["program"]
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
    identity = "port" if connection["transport"] == "astm-serial" else "listen"
    if any(
        s.connection.get(identity) == connection[identity]
        for s in Device.objects.filter(gateway=device.gateway).exclude(pk=device.pk)
    ):
        raise services.Conflict(PORT_TAKEN)
    before = device.connection
    device.connection = connection
    # What the lab PC last reported was about the old address.
    for stale in ("last_error", "refused_peer", "listening", "connected", "program"):
        device.telemetry.pop(stale, None)
    device.save(update_fields=["connection", "telemetry"])
    audit_device(
        request,
        device,
        "connection_changed",
        device.id,
        before=before,
        after=connection,
    )
    return Response(device_data(device))


@operation("POST", "approve")
def ignore(request, facility, pk):
    device = locked_device(facility, pk)
    codes = sorted(set(validated(inputs.IgnoreInput, request)["codes"]))
    known = {a["code"] for a in get_profile(device.profile)["assays"]}
    if not set(codes) <= known:
        raise ValidationError({"codes": ["Choose tests this analyzer sends."]})
    device.ignored_codes = codes
    device.save(update_fields=["ignored_codes"])
    audit_device(request, device, "ignored_codes_changed", device.id, codes=codes)
    return Response({"ignored_codes": codes})


@operation("POST", "manage")
def pause(request, facility, pk):
    device = locked_device(facility, pk)
    data = validated(inputs.PauseInput, request)
    device.paused = data["paused"]
    device.save(update_fields=["paused"])
    audit_device(request, device, "pause_changed", device.id, paused=device.paused)
    return Response(device_data(device))


@operation("POST", "manage")
def pause_profile(request, facility, profile):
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
        audit_device(
            request,
            device,
            "profile_pause_changed",
            hold.id,
            profile=profile,
            paused=hold.paused,
        )
    return Response({"profile": profile, "paused": hold.paused})


@operation("GET", "approve")
def activities(request, facility):
    return Response(
        {
            "results": activity_config.get_activities(
                facility, request.query_params.get("title", "")[:160]
            )
        }
    )


@operation("POST", "approve")
def preview_activities(request, facility, pk):
    device = locked_device(facility, pk)
    data = validated(activity_config.SelectionInput, request)
    return Response(activity_config.preview(device, data, request.user))


@operation("POST", "approve")
def approve_activities(request, facility, pk):
    activity_config.ownership_lock(tenant(), facility)
    device = locked_device(facility, pk)
    data = validated(activity_config.ApprovalInput, request)
    return Response(activity_config.approve(device, data, request.user))


@operation("GET", "approve")
def definitions(request, facility):
    return Response(
        {
            "results": clinical.list_definitions(
                facility, request.query_params.get("title", "")[:160]
            )
        }
    )


def order_locations(facility, device=None):
    try:
        selected, encounters = scope_ids()
    except (OSError, ValueError):
        # A broken env value: show nothing ticked so the operator can save a fix.
        selected, encounters = [], []
    activities = activity_config.bound_summary(device) if device else []
    if device and not (selected and activities):
        return {"warnings": []}
    care = clinical.scoped(facility)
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


@operation("GET", "read")
def locations(request, facility):
    machine = serializers.UUIDField(allow_null=True).run_validation(
        request.query_params.get("machine") or None
    )
    device = locked_device(facility, machine) if machine else None
    return Response(order_locations(facility, device))


@operation("POST", "manage")
def save_order_locations(request, facility):
    data = validated(inputs.OrderLocations, request)
    locations = sorted({str(x) for x in data["locations"]})
    encounters = sorted({str(x) for x in data["encounters"]})
    if not locations and not encounters:
        raise ValidationError("Choose at least one order location.")
    known = {uuid_text(row["id"]) for row in clinical.scoped(facility).locations()}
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
    return Response({"locations": locations, "encounters": encounters})
