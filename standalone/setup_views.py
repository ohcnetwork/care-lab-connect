"""Operator routes that connect lab PCs and set analyzers up."""

import hashlib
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
from .http import digest, locked_device, operation, validated
from .models import Device, Gateway, Mapping, OrderScope, ProfileHold, Receipt
from .operators import operator_identifier, tenant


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
        raise services.Conflict("A device already uses this name.")
    connection = data["connection"]
    identity = "port" if connection["transport"] == "astm-serial" else "listen"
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
    return Response(device_data(device))


@operation("POST", "approve")
def add_mapping(request, facility):
    data = validated(inputs.MappingInput, request)
    device = locked_device(facility, data.pop("device_id"))
    data.pop("contract_version", None)
    definition = clinical.get_definition(device, data["definition_id"])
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
            return Response({"id": prior.id, "version": prior.version})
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
    return Response({"id": record.id, "version": record.version})


@operation("POST", "review")
def commission(request, facility, pk):
    device = locked_device(facility, pk)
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
    return Response(commissioning_view(device))


@operation("POST", "approve")
def activate(request, facility, pk):
    device = locked_device(facility, pk)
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
                for m in activity_config.current_approvals(device)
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
    return Response(device_data(device))


@operation("POST", "manage")
def edit_connection(request, facility, pk):
    device = locked_device(facility, pk)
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
    identity = "port" if connection["transport"] == "astm-serial" else "listen"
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
    services.audit(
        device.gateway,
        "ignored_codes_changed",
        device.id,
        device=device,
        actor=request.user,
        codes=codes,
    )
    return Response({"ignored_codes": codes})


@operation("POST", "manage")
def pause(request, facility, pk):
    device = locked_device(facility, pk)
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
