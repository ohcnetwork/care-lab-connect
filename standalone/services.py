"""Delivery ledger. All changes to work or attempts run under the device lock."""

import uuid
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import APIException, ValidationError

from labconnect.protocol import (
    parse_ack,
    parse_query,
    render_order,
    render_query_response,
)

from .models import Assignment, AssignmentRevision, Attempt, Audit, Device, Issue


class Conflict(APIException):
    status_code = 409
    default_detail = "The requested transition is no longer available."


def active(device):
    return (
        device.status in {"simulated", "bench_verified"} and not device.effective_paused
    )


def silent_minutes(device, last_receipt, now=None):
    """Minutes an active analyzer has sent no result, when that silence needs a look."""
    now = now or timezone.now()
    limit = timedelta(minutes=settings.LABCONNECT_SILENCE_MINUTES)
    if not active(device) or (last_receipt and now - last_receipt < limit):
        return None
    if {"push", "query"}.intersection(device.capabilities):
        # Only work that has waited a full window counts, so a new tube after a quiet night does not alarm.
        waiting = Assignment.objects.filter(
            device=device,
            status__in={"available", "claimed", "transmitting", "sent"},
            created_at__lte=now - limit,
        )
        if not waiting.exists():
            return None
    else:
        hours = settings.LABCONNECT_LAB_HOURS
        if not hours:
            return None
        start, end = hours
        hour = timezone.localtime(now).hour
        if not (start <= hour < end if start < end else not end <= hour < start):
            return None
    return int((now - (last_receipt or device.created_at)).total_seconds() // 60)


def work_rows(item):
    return [
        dict(
            work_id=str(item.id),
            version=item.revision,
            order_code=assay["code"],
            specimen_type=assay["specimen_type"],
            accession=item.accession,
        )
        for assay in item.assays
    ]


def audit(gateway, action, subject, *, device=None, actor=None, **details):
    Audit.objects.create(
        gateway=gateway,
        device=device,
        actor=actor,
        action=action,
        subject=subject,
        details=details,
    )


def save_revision(item, eligible):
    AssignmentRevision.objects.create(
        assignment=item,
        revision=item.revision,
        delivery_id=item.delivery_id,
        accession=item.accession,
        profile=item.device.profile,
        assays=item.assays,
        eligible=eligible,
    )


def require_review(item, code, detail):
    Issue.objects.get_or_create(
        device=item.device,
        assignment=item,
        code=code,
        open=True,
        defaults={"detail": f"Sample {item.accession}: {detail}"},
    )


@transaction.atomic
def revise_assignment(
    device,
    service_request_id,
    specimen_id,
    accession,
    assays,
    mode,
):
    """Persist authoritative intent. An amendment cannot undo a wire exchange."""
    device = Device.objects.select_for_update(no_key=True).get(pk=device.pk)
    item = (
        Assignment.objects.select_for_update(no_key=True)
        .filter(
            device=device,
            service_request_id=service_request_id,
            specimen_id=specimen_id,
            parent=None,
        )
        .first()
    )
    eligible = bool(assays)
    if not item:
        if not eligible:
            return None
        item = Assignment.objects.create(
            device=device,
            service_request_id=service_request_id,
            specimen_id=specimen_id,
            accession=accession,
            assays=assays,
            mode=mode,
        )
        save_revision(item, True)
        return item
    previous = AssignmentRevision.objects.get(delivery_id=item.delivery_id)
    if (item.assays, item.accession, previous.eligible) == (
        assays,
        accession,
        eligible,
    ):
        return item
    # A child rerun uses the same authority. A changed order invalidates every open child.
    for child in (
        Assignment.objects.select_for_update(no_key=True)
        .filter(parent=item)
        .exclude(status__in=["completed", "canceled"])
    ):
        if child.status in {"available", "claimed"}:
            child.status = "canceled"
        else:
            child.status = "reconciliation"
            require_review(
                child,
                "amended_rerun",
                "The order changed in CARE after a repeat was sent to the analyzer. Check on the analyzer which tests it ran, then press Mark as done and say what you saw.",
            )
        child.save(update_fields=["status"])
    if item.status in {"available", "claimed", "canceled"}:
        item.status = "available" if eligible else "canceled"
        item.mode = mode  # An explicit push authorized only the superseded revision.
    else:
        item.status = "reconciliation"
        require_review(
            item,
            "amended_after_presentation",
            "The order changed in CARE after it was sent to the analyzer. Check on the analyzer which tests it ran, then press Mark as done and say what you saw.",
        )
    item.assays = assays
    item.accession = accession
    item.revision += 1
    item.delivery_id = uuid.uuid4()
    item.save()
    save_revision(item, eligible)
    return item


def _attempt(item, mode, status, wire, request_id=""):
    return Attempt.objects.create(
        assignment=item,
        delivery_id=item.delivery_id,
        revision=item.revision,
        mode=mode,
        status=status,
        wire=wire,
        assays=item.assays,
        request_id=request_id,
        lease_until=timezone.now() + timedelta(seconds=30),
    )


def query(device, payload):
    from . import clinical

    question = parse_query(device.profile, payload)
    if not active(device) or "query" not in device.capabilities:
        return render_query_response(device.profile, question, [], "unavailable"), []
    accession = clinical.resolve_accession(device, question["accession"])
    if accession is None:
        return render_query_response(device.profile, question, [], "unknown"), []
    clinical.sync_device(device, accession=accession)
    if (
        Assignment.objects.filter(
            device=device,
            accession=accession,
            mode="query",
            status__in=["unknown", "transmitting", "reconciliation"],
        )
        .exclude(assays=[])
        .exists()
    ):
        return render_query_response(device.profile, question, [], "unavailable"), []
    items = list(
        Assignment.objects.select_for_update(no_key=True)
        .exclude(sourceanalyte__disposition="posted")
        .filter(
            device=device,
            accession=accession,
            mode="query",
            status__in=["available", "sent"],
        )
        .order_by("id")
    )
    rows = [row for item in items for row in work_rows(item)]
    wire = render_query_response(
        device.profile,
        {**question, "accession": accession},
        rows,
        "ok" if rows else "empty",
    )
    attempts = []
    for item in items:
        attempt = _attempt(item, "query", "transmitting", wire, question["message_id"])
        # A concurrent lookup must re-evaluate authority. Profile work IDs deduplicate repeated presentation.
        item.status = "sent" if item.status == "sent" else "transmitting"
        item.save(update_fields=["status"])
        attempts.append(attempt)
    return wire, attempts


def expire_attempts(device):
    """Only unconfirmed leases are reclaimable. An abandoned send always needs a decision."""
    for attempt in (
        Attempt.objects.select_for_update(no_key=True)
        .filter(
            assignment__device=device,
            status__in=["claimed", "transmitting"],
            lease_until__lt=timezone.now(),
        )
        .select_related("assignment")
    ):
        item = attempt.assignment
        if attempt.status == "claimed":
            attempt.status = "expired"
            if item.delivery_id == attempt.delivery_id and item.status == "claimed":
                item.status = "available"
                item.save(update_fields=["status"])
        else:
            attempt.status = "unknown"
            if item.delivery_id == attempt.delivery_id and item.status in {
                "transmitting",
                "sent",
            }:
                item.status = "unknown"
                item.save(update_fields=["status"])
            require_review(
                item,
                "unknown_delivery",
                "The analyzer did not say whether it got this order. Check its worklist, then press Mark as done and say what you saw.",
            )
        attempt.save(update_fields=["status", "updated_at"])


def lease(device):
    from . import clinical

    expire_attempts(device)
    if not active(device) or "push" not in device.capabilities:
        return None
    work = (
        Assignment.objects.filter(device=device, mode="push", status="available")
        .exclude(sourceanalyte__disposition="posted")
        .order_by("created_at", "id")
    )
    candidate = work.first()
    if not candidate:
        return None
    clinical.sync_device(device, accession=candidate.accession)
    item = work.select_for_update(no_key=True).filter(pk=candidate.pk).first()
    if not item:
        return None
    attempt = _attempt(
        item, "push", "claimed", render_order(device.profile, work_rows(item))
    )
    item.status = "claimed"
    item.save(update_fields=["status"])
    return attempt


def confirm(device, attempt):
    from . import clinical

    clinical.sync_device(device, accession=attempt.assignment.accession)
    item = Assignment.objects.select_for_update(no_key=True).get(
        pk=attempt.assignment_id
    )
    if (
        not active(device)
        or "push" not in device.capabilities
        or attempt.status != "claimed"
        or item.status != "claimed"
        or item.delivery_id != attempt.delivery_id
        or attempt.lease_until <= timezone.now()
    ):
        return False
    attempt.status = item.status = "transmitting"
    attempt.lease_until = timezone.now() + timedelta(seconds=30)
    attempt.save(update_fields=["status", "lease_until", "updated_at"])
    item.save(update_fields=["status"])
    return True


@transaction.atomic
def outcome(device, attempt, state, response, transmission=None):
    targets = (
        {"acknowledged", "rejected", "unknown"}
        if attempt.mode == "push"
        else {"sent", "unknown"}
    )
    if state not in targets:
        raise ValidationError("Unexpected delivery outcome.")
    if transmission:
        length = len(attempt.wire)
        count = transmission["byte_count"]
        if (
            transmission["expected_bytes"] != length
            or not 0 <= count <= length
            or (
                state != "unknown"
                and (count != length or transmission["ack_class"] != "complete")
            )
        ):
            raise ValidationError(
                "Transmission evidence does not match the authorized wire exchange."
            )
        event, _ = Audit.objects.get_or_create(
            gateway=device.gateway,
            device=device,
            subject=attempt.id,
            action="transport_" + state,
            defaults={"details": transmission},
        )
        if event.details != transmission:
            raise Conflict(
                "Outcome replay conflicts with the original transmission evidence."
            )
    if attempt.status == state:
        if attempt.response is None and state == "unknown":
            # Lease expiry can precede the edge's first upload of a partial native ACK.
            attempt.response = response
            attempt.save(update_fields=["response", "updated_at"])
            return
        if bytes(attempt.response or b"") != response:
            raise Conflict("Outcome replay conflicts with the original response.")
        return
    if attempt.status not in {"transmitting", "unknown"}:
        raise Conflict("Attempt is not awaiting an instrument outcome.")
    item = Assignment.objects.select_for_update(no_key=True).get(
        pk=attempt.assignment_id
    )
    if state in {"acknowledged", "rejected"}:
        ack = parse_ack(device.profile, response)
        if ack["message_id"] != f"{item.id}.{attempt.revision}" or (
            ack["code"] == "AA"
        ) != (state == "acknowledged"):
            raise ValidationError("The acknowledgment does not match this delivery.")
    attempt.status = state
    attempt.response = response
    attempt.save(update_fields=["status", "response", "updated_at"])
    if item.delivery_id == attempt.delivery_id and item.status in {
        "transmitting",
        "sent",
        "unknown",
    }:
        item.status = state
        item.save(update_fields=["status"])
    if state in {"unknown", "rejected"}:
        require_review(
            item,
            "instrument_" + state,
            "The analyzer refused this order, or did not say whether it got it. Check its worklist, then press Mark as done and say what you saw.",
        )
    audit(
        device.gateway,
        "delivery_" + state,
        attempt.id,
        device=device,
        revision=attempt.revision,
    )
