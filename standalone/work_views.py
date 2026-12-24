"""Operator routes for orders, receipts and open issues."""

import secrets
from datetime import datetime, timedelta
from datetime import timezone as tz
from uuid import uuid4

from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response

from labconnect import inputs
from labconnect.protocol import ProtocolError, deidentified_copy

from . import clinical, services
from .http import digest, encoded, locked_device, operation, validated
from .models import Assignment, Device, Issue, Receipt
from .operators import operator_identifier, tenant


@operation("POST", "review")
def refresh(request, facility):
    validated(inputs.Empty, request)
    for device in Device.objects.filter(
        gateway__tenant=tenant(),
        gateway__facility_id=facility,
        gateway__revoked=False,
    ).order_by("id"):
        if services.active(device):
            clinical.sync_device(device)
    return Response({"refreshed": True})


def fresh_work(facility, pk):
    """Re-read this order in CARE under the device lock, then lock the work itself."""
    stub = get_object_or_404(
        Assignment,
        pk=pk,
        device__gateway__facility_id=facility,
        device__gateway__tenant=tenant(),
    )
    device = locked_device(facility, stub.device_id)
    clinical.sync_device(device, accession=stub.accession)
    item = Assignment.objects.select_for_update(no_key=True).get(pk=pk)
    if not services.active(device) or not services.eligible_now(item):
        raise services.Conflict("Check instrument activation and order freshness.")
    return device, item


@operation("POST", "review")
def send(request, facility, pk):
    validated(inputs.Empty, request)
    device, item = fresh_work(facility, pk)
    if item.status != "available" or "push" not in device.capabilities:
        raise services.Conflict(
            "Only an available order on a push-capable device can be queued."
        )
    item.mode = "push"
    item.save(update_fields=["mode"])
    services.audit(
        device.gateway,
        "send",
        item.id,
        device=device,
        actor=request.user,
        revision=item.revision,
    )
    return Response({"id": item.id, "status": item.status, "mode": item.mode})


@operation("POST", "review")
def rerun(request, facility, pk):
    data = validated(inputs.Reason, request)
    device, item = fresh_work(facility, pk)
    if item.status not in {"completed", "reconciled", "rejected"} or not item.assays:
        raise services.Conflict("Resolve the previous run before ordering a repeat.")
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
        "rerun",
        item.id,
        device=device,
        actor=request.user,
        revision=item.revision,
        reason=data["reason"],
    )
    return Response({"id": item.id, "status": item.status, "mode": item.mode})


def close_delivery(assignment_id, disposition):
    """Record what happened at the bench for a delivery whose outcome was uncertain."""
    item = Assignment.objects.select_for_update(no_key=True).get(pk=assignment_id)
    if item.status not in {"unknown", "reconciliation", "rejected"}:
        return
    if disposition == "reviewed":
        raise ValidationError(
            "Confirm the bench outcome before closing an uncertain delivery."
        )
    item.status = "reconciled"
    item.evidence = {**item.evidence, "confirmed_disposition": disposition}
    item.save(update_fields=["status", "evidence"])


@operation("POST", "review")
def resolve(request, facility, pk):
    data = validated(inputs.Resolution, request)
    issue = get_object_or_404(
        Issue,
        pk=pk,
        device__gateway__tenant=tenant(),
        device__gateway__facility_id=facility,
    )
    device = locked_device(facility, issue.device_id)
    issue = Issue.objects.select_for_update(no_key=True).get(pk=issue.pk)
    if not issue.open:
        raise services.Conflict("This case has already been resolved.")
    if issue.assignment_id:
        close_delivery(issue.assignment_id, data["disposition"])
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


@operation("GET", "approve")
def raw(request, facility, pk):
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
    return Response(
        {
            "receipt_id": item.id,
            "wire_b64": encoded(item.wire),
            "profile": item.profile,
            "digest": item.digest,
        }
    )


@operation("POST", "review")
def test_copy(request, facility, pk):
    """Replay a stored message, de-identified, to a CARE test sample the operator typed."""
    sample_id = validated(inputs.TestCopyInput, request)["sample_id"]
    source = get_object_or_404(
        Receipt,
        pk=pk,
        device__gateway__facility_id=facility,
        device__gateway__tenant=tenant(),
    )
    device = locked_device(facility, source.device_id)
    if not clinical.may_post(device, test_copy=True) or device.gateway.revoked:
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
    pairs, reason = clinical.lookup(device, sample_id)
    if not any(clinical.collected(tube) for _, tube in pairs):
        raise ValidationError(
            reason if not pairs else "This sample is not marked collected in CARE yet."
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
    return Response({"receipt_id": copy.id, "status": copy.status})
