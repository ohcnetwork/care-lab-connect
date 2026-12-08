"""Reconcile original wire evidence with stock CARE without retrying an uncertain write."""

import hashlib
import json
from contextlib import contextmanager
from datetime import datetime
from uuid import UUID

from django.db import connection, transaction
from django.utils import timezone

from labconnect.protocol import ProtocolError, get_profile, parse_result

from .activity_config import activity_evidence
from .care_api import CareUnavailable, CareWriteRejected, order_in_scope
from .clinical import (
    approvals,
    identity,
    observation_matches,
    scoped,
    specimen_matches,
    sync_device,
    tube_for,
    valid_order,
)
from .clinical_models import (
    ParsedRun,
    ReportWrite,
    SourceAnalyte,
    SourceMessage,
    TubeLink,
)
from .models import Assignment, AssignmentRevision, Issue, Mapping, Receipt
from .services import Conflict, active, audit, eligible_now


class NeedsReview(Exception):
    """Only safe, operator-facing reasons belong in this exception."""


class NotOrdered(NeedsReview):
    """A mapped value that no current order on this tube asks for.

    Full-panel analyzers report every assay on each run. A value outside the
    ordered tests is kept as evidence but posted nowhere and needs no review.
    Paths that may not set values aside treat it as an ordinary review.
    """


@contextmanager
def serial(key):
    # A session lock serializes this installation's workers across autocommit
    # boundaries. Database transactions never span an outbound clinical POST.
    ident = int.from_bytes(
        hashlib.sha256(str(key).encode()).digest()[:8], "big", signed=True
    )
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_lock(%s)", [ident])
    try:
        yield
    finally:
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_unlock(%s)", [ident])


def _issue(receipt, reason, code="clinical_review", assignment=None):
    Issue.objects.get_or_create(
        device=receipt.device,
        receipt=receipt,
        assignment=assignment,
        code=code,
        detail=reason,
        open=True,
    )


def _report_identity(report, order):
    return (
        report
        and (report.get("service_request") or {}).get("id") == order["id"]
        and ((report.get("encounter") or {}).get("facility") or {}).get("id")
        == identity(order)[0]
        and (report.get("encounter") or {}).get("id") == identity(order)[1]
        and ((report.get("encounter") or {}).get("patient") or {}).get("id")
        == identity(order)[2]
    )


def _match(row, parsed, allow_new):
    dev = row.run.device
    care = scoped(dev.gateway.facility_id)
    found = tube_for(dev.gateway.facility_id, row.run.accession)
    if not found:
        raise NeedsReview(
            "The tube is unknown or ambiguous. Verify its accession in CARE."
        )
    owner, tube = found
    sync_device(dev, accession=tube["accession_identifier"])
    candidates = Assignment.objects.filter(device=dev, specimen_id=tube["id"])
    if parsed.get("work_id"):
        try:
            candidates = candidates.filter(pk=UUID(parsed["work_id"]))
        except ValueError:
            raise NeedsReview(
                "The returned work identifier does not identify this order."
            ) from None
    matches = []
    for work in candidates:
        if parsed.get("work_version") and work.revision != parsed["work_version"]:
            continue
        for assay in work.assays:
            if assay["specimen_type"] != row.run.specimen_type:
                continue
            for mapping in assay["result_mappings"]:
                if mapping["code"] == row.code:
                    matches.append((work, assay, mapping))
    if len(matches) != 1:
        if not matches:
            # Preserve the linked original in a signed/withdrawn report where
            # the current assignment has no dispatchable assays.
            history = AssignmentRevision.objects.filter(
                assignment__in=candidates, eligible=True
            ).order_by("-revision")
            if parsed.get("work_version"):
                history = history.filter(revision=parsed["work_version"])
            targets = {
                (str(r.assignment.service_request_id), a["definition_id"])
                for r in history
                for a in r.assays
                if a["specimen_type"] == row.run.specimen_type
                and any(m["code"] == row.code for m in a["result_mappings"])
            }
            if len(targets) == 1:
                sr, definition_id = next(iter(targets))
                order = care.order(sr)
                if order:
                    previous = _previous(care, order, definition_id)
                    _save_original(row, previous)
            elif (
                not targets
                and any(
                    a["specimen_type"] == row.run.specimen_type
                    for work in candidates
                    for a in work.assays
                )
                and Mapping.objects.filter(
                    device=dev, direction="result", source_code=row.code
                ).exists()
            ):
                # The tube has current work for this specimen here and the
                # facility maps this value, but no ordered test includes it.
                # Unmapped values, specimen mismatches and tubes without
                # current work still need review.
                raise NotOrdered(
                    "Not ordered for this tube. Kept as instrument evidence only."
                )
        raise NeedsReview(
            "Review the ordered assay, source mapping and exact run. Current work is missing or ambiguous."
        )
    work, assay, mapped = matches[0]
    row.assignment, row.revision = work, work.revision
    row.mapping = Mapping.objects.get(
        device=dev,
        pk=mapped["id"],
        direction="result",
        definition_id=assay["definition_id"],
    )
    if not allow_new and row.mapping.created_at > row.receipt.captured_at:
        raise NeedsReview(
            "The mapping was approved after capture. Preview a mapping repair."
        )
    eligible = (
        {"available", "completed"}
        if work.mode == "results"
        else {"sent", "acknowledged", "completed"}
    )
    if work.status not in eligible or not eligible_now(work):
        raise NeedsReview(
            "Confirm the ordered version and instrument acceptance at the bench."
        )
    order = (
        owner
        if owner["id"] == str(work.service_request_id)
        else care.order(work.service_request_id)
    )
    linked = order and (
        owner["id"] == order["id"]
        or TubeLink.objects.filter(
            facility_id=dev.gateway.facility_id,
            specimen_id=tube["id"],
            service_request_id=order["id"],
        ).exists()
    )
    if not linked or not valid_order(order, owner, tube) or not active(dev):
        raise NeedsReview(
            "The CARE order or specimen is no longer eligible for this result."
        )
    if datetime.fromisoformat(order["created_date"]) > row.receipt.captured_at:
        raise NeedsReview("This order was created after the result was captured.")
    panel = care.panel(order)
    defs = [
        d
        for d in (panel or {}).get("observation_result_requirements", [])
        if d["id"] == assay["definition_id"]
        and (d.get("facility") or {}).get("id") == care.facility
    ]
    if len(defs) != 1 or defs[0].get("status") != "active":
        raise NeedsReview(
            "The definition is no longer an active member of this CARE panel."
        )
    return care, order, defs[0]


def _value(row, definition):
    source = row.source
    flags = {
        f
        for a in get_profile(row.receipt.profile)["assays"]
        if a["code"] == row.code
        for f in a["flags"]
    }
    if source["flags"] and source["flags"] not in flags:
        raise NeedsReview("The instrument flag is not approved for this assay.")
    if source["value_type"] == "missing" or source["comparator"]:
        raise NeedsReview(
            "Verify the missing or bounded instrument value before clinical entry."
        )
    unit = definition.get("permitted_unit") or {}
    if source["unit"] != row.mapping.unit or source["unit"] != unit.get("code", ""):
        raise NeedsReview(
            "The raw and approved CARE units differ. Review the result mapping."
        )
    kind = definition["permitted_data_type"]
    if source["value_type"] == "numeric" and kind in {"quantity", "decimal", "integer"}:
        if kind == "integer" and not source["value"].lstrip("+-").isdigit():
            raise NeedsReview(
                "This result cannot be represented as the configured integer."
            )
        return {"value": source["value"], **({"unit": unit} if unit else {})}
    if source["value_type"] in {"text", "coded"} and kind in {"text", "string"}:
        return {"value": source["value"]}
    raise NeedsReview("The instrument value type requires clinical review.")


def _previous(care, order, definition_id):
    previous = []
    for report in care.reports(identity(order)[2], order["id"]):
        detail = care.report(identity(order)[2], report["id"])
        if not _report_identity(detail, order):
            raise CareUnavailable()
        for obs in detail.get("observations", []):
            if (obs.get("observation_definition") or {}).get("id") == str(
                definition_id
            ):
                previous.append((detail, obs))
    return previous


def _save_original(row, previous):
    if len(previous) == 1:
        report, obs = previous[0]
        row.original_observation_id = obs["id"]
        row.original_value = obs["value"]
        row.report_id = report["id"]
        row.patient_id = report["encounter"]["patient"]["id"]


def _matching_report(care, order, anchor, marker):
    reports = care.reports(anchor.patient_id, order["id"])
    if any(r["status"] == "final" for r in reports):
        raise NeedsReview(
            "A signed CARE report exists. Follow the laboratory amendment procedure."
        )
    if anchor.report_id:
        selected = [r for r in reports if r["id"] == str(anchor.report_id)]
    elif anchor.attempted_at:
        selected = [r for r in reports if r.get("note") == marker]
    elif str(anchor.slot) == order["id"]:
        selected = reports
    else:
        selected = []
    if len(selected) > 1:
        raise NeedsReview(
            "More than one CARE report matches. A clinician must select the report."
        )
    if not selected:
        if anchor.attempted_at or anchor.report_id:
            raise NeedsReview(
                "CARE report creation has an uncertain outcome. Check the report before any manual recovery."
            )
        return None
    report = care.report(anchor.patient_id, selected[0]["id"])
    if not _report_identity(report, order) or report["status"] != "preliminary":
        raise NeedsReview(
            "The target CARE report or its status changed. Review before posting."
        )
    if anchor.attempted_at and (
        report.get("note") != marker
        or (report.get("created_by") or {}).get("username") != care.username
    ):
        raise NeedsReview(
            "The returned report does not match this service account's durable write evidence."
        )
    if not anchor.report_id:
        anchor.report_id = report["id"]
        anchor.save(update_fields=["report_id"])
    return report


def _report(care, order, row):
    patient = identity(order)[2]
    slot = row.assignment_id if row.assignment.parent_id else order["id"]
    anchor, _ = ReportWrite.objects.get_or_create(
        facility_id=care.facility,
        slot=slot,
        defaults={"order_id": order["id"], "patient_id": patient},
    )
    if str(anchor.order_id) != order["id"] or str(anchor.patient_id) != patient:
        raise NeedsReview(
            "The original report reference no longer matches the CARE patient and order."
        )
    marker = f"Lab Connect preliminary report {anchor.pk}."
    report = _matching_report(care, order, anchor, marker)
    if report:
        return report
    panel = care.panel(order)
    codes = (panel or {}).get("diagnostic_report_codes") or []
    if len(codes) > 1:
        raise NeedsReview("Select the diagnostic report code for this panel in CARE.")
    payload = {
        "service_request": order["id"],
        "status": "preliminary",
        "note": marker,
        "category": {
            "code": "LAB",
            "display": "Laboratory",
            "system": "http://terminology.hl7.org/CodeSystem/v2-0074",
        },
    }
    if codes:
        payload["code"] = codes[0]
    anchor.attempted_at = timezone.now()
    anchor.save(update_fields=["attempted_at"])
    try:
        care.create_report(patient, payload)
    except (CareUnavailable, CareWriteRejected):
        pass
    return _matching_report(care, order, anchor, marker)


def _readback(row, care):
    report = care.report(row.patient_id, row.report_id)
    work = row.assignment
    if (
        not report
        or ((report.get("encounter") or {}).get("facility") or {}).get("id")
        != care.facility
        or (report.get("service_request") or {}).get("id")
        != str(work.service_request_id)
        or ((report.get("encounter") or {}).get("patient") or {}).get("id")
        != str(row.patient_id)
    ):
        raise NeedsReview(
            "The intended CARE report changed. Review the remote write outcome."
        )
    expected = row.expected
    matching = [
        o for o in report.get("observations", []) if o.get("note") == expected["note"]
    ]
    if len(matching) == 1:
        obs = matching[0]
        if observation_matches(obs, expected, care.username):
            row.observation_id = obs["id"]
            row.disposition = "posted"
            row.reason = ""
            return
    raise NeedsReview(
        "CARE observation delivery is uncertain. Compare the report and source; the bridge will not resend this write."
    )


def _prepare(row, parsed, allow_new):
    if row.source["status"] == "C":
        old = list(
            SourceAnalyte.objects.filter(
                run=row.run, code=row.code, observation_id__isnull=False
            )[:2]
        )
        if len(old) == 1:
            original = old[0]
            row.assignment, row.revision, row.mapping = (
                original.assignment,
                original.revision,
                original.mapping,
            )
            row.original_observation_id, row.original_value = (
                original.observation_id,
                original.expected["value"],
            )
            row.report_id, row.patient_id = original.report_id, original.patient_id
            report = scoped(row.run.device.gateway.facility_id).report(
                row.patient_id, row.report_id
            )
            current = [
                o
                for o in (report or {}).get("observations", [])
                if o["id"] == str(row.original_observation_id)
            ]
            if len(current) == 1:
                row.original_value = current[0]["value"]
            raise NeedsReview(
                "Proposed correction. Compare the original and use the laboratory amendment procedure."
            )
    care, order, definition = _match(row, parsed, allow_new)
    previous = _previous(care, order, definition["id"])
    _save_original(row, previous)
    if row.source["status"] == "C":
        raise NeedsReview(
            "Proposed correction. Review the original and use the laboratory amendment procedure."
        )
    if previous:
        prior_ids = [o["id"] for _, o in previous]
        if SourceAnalyte.objects.filter(
            run=row.run, code=row.code, source=row.source, observation_id__in=prior_ids
        ).exists():
            row.disposition = "duplicate"
            return None
        safe_repeat = (
            row.assignment.parent_id
            and parsed.get("work_id") == str(row.assignment_id)
            and len(previous) == 1
            and SourceAnalyte.objects.filter(
                assignment_id=row.assignment.parent_id, observation_id=prior_ids[0]
            ).exists()
        )
        if not safe_repeat:
            raise NeedsReview(
                "An observation already exists. Review the manual entry, repeat or proposed amendment."
            )
    if any(r["status"] == "final" for r in order.get("diagnostic_reports", [])):
        raise NeedsReview(
            "A signed CARE report exists. Follow the laboratory amendment procedure."
        )
    return care, order, definition, _value(row, definition)


def _current_work(row, panel, tube, order):
    work = Assignment.objects.select_related("device__gateway").get(
        pk=row.assignment_id
    )
    approval = activity_evidence(work.device, panel) if panel else None
    valid_selection = approval is not None and any(
        a["definition_id"] == str(row.mapping.definition_id)
        and a.get("activity_approval", "legacy") == approval
        for a in work.assays
    )
    if (
        not valid_selection
        or (
            approval != "legacy"
            and (not order_in_scope(order) or not specimen_matches(panel, tube))
        )
        or work.revision != row.revision
        or work.status not in {"available", "sent", "acknowledged", "completed"}
        or not eligible_now(work)
        or work.device.gateway.revoked
        or not active(work.device)
    ):
        raise NeedsReview(
            "The gateway, instrument or assignment changed before clinical entry."
        )
    if approval != "legacy":
        targets = [
            d
            for d in panel.get("observation_result_requirements") or []
            if d["id"] == str(row.mapping.definition_id)
        ]
        mapped = (
            approvals(work.device, panel, targets[0], tube)
            if len(targets) == 1
            else None
        )
        if not mapped or str(row.mapping_id) not in {
            m["id"] for m in mapped["result_mappings"]
        }:
            raise NeedsReview(
                "The approved result mapping changed before clinical entry."
            )


def _fresh_target(care, order, definition, row):
    fresh = tube_for(row.run.device.gateway.facility_id, row.run.accession)
    if not fresh:
        raise NeedsReview(
            "The specimen changed before posting. Review the accession in CARE."
        )
    owner, tube = fresh
    current_order = owner if owner["id"] == order["id"] else care.order(order["id"])
    if (
        not current_order
        or not valid_order(current_order, owner, tube)
        or current_order.get("modified_date") != order.get("modified_date")
        or tube["id"] != str(row.assignment.specimen_id)
    ):
        raise NeedsReview("The CARE order or specimen changed before posting.")
    available_panel = care.panel(current_order)
    _current_work(row, available_panel, tube, current_order)
    eligible_definitions = (available_panel or {}).get(
        "observation_result_requirements"
    ) or []
    if (available_panel or {}).get(
        "status"
    ) != "active" or definition not in eligible_definitions:
        raise NeedsReview(
            "The ordered observation definition changed before clinical entry."
        )
    return current_order


def _apply(row, parsed, allow_new=False):
    if connection.in_atomic_block:
        raise RuntimeError("Commit clinical write evidence before contacting CARE.")
    if row.attempted_at:
        _readback(row, scoped(row.run.device.gateway.facility_id))
        return
    prepared = _prepare(row, parsed, allow_new)
    if not prepared:
        return
    care, order, definition, value = prepared
    with serial("order/" + order["id"]):
        # A remote writer could have acted since preparation; repeat the native report checks.
        current_order = _fresh_target(care, order, definition, row)
        report = _report(care, current_order, row)
        # Report acquisition may itself have created a remote resource and
        # required readback. Re-read the stock authorization target and the
        # selected report immediately before persisting the observation intent.
        current_order = _fresh_target(care, order, definition, row)
        report = care.report(identity(current_order)[2], report["id"])
        if (
            not _report_identity(report, current_order)
            or report["status"] != "preliminary"
        ):
            raise NeedsReview("The CARE report changed before clinical entry.")
        current = [
            o
            for o in report.get("observations", [])
            if (o.get("observation_definition") or {}).get("id") == definition["id"]
        ]
        if current:
            _save_original(row, [(report, o) for o in current])
            raise NeedsReview(
                "An observation now exists in the selected report. Compare it before clinical entry."
            )
        note = (
            f"Lab Connect source {row.pk}. Instrument flag {row.source['flags'] or 'unreported'}. "
            f"Source interval {row.source['reference_range'] or 'unreported'}. Source status {row.source['status']}."
        )
        row.report_id, row.patient_id = report["id"], identity(order)[2]
        effective = row.source["instrument_time"] or row.receipt.captured_at.isoformat()
        row.expected = {
            "note": note,
            "value": value,
            "definition_id": definition["id"],
            "value_type": definition["permitted_data_type"],
            "effective_datetime": effective,
        }
        row.attempted_at = timezone.now()
        row.save()
        body = {
            "observation_definition": definition["slug"],
            "observation": {
                "status": "final",
                "value_type": definition["permitted_data_type"],
                "value": value,
                "effective_datetime": effective,
                "note": note,
                "category": {
                    "system": "http://terminology.hl7.org/CodeSystem/observation-category",
                    "code": "laboratory",
                    "display": "Laboratory",
                },
            },
        }
        try:
            care.add_observation(row.patient_id, row.report_id, body)
        except (CareUnavailable, CareWriteRejected):
            pass
        _readback(row, care)


def _finish(row):
    with transaction.atomic():
        row.save()
        if row.disposition != "posted":
            return
        work = Assignment.objects.select_for_update().get(pk=row.assignment_id)
        audit(
            work.device.gateway,
            "clinical.preliminary",
            row.pk,
            device=work.device,
            report=str(row.report_id),
            observation=str(row.observation_id),
            mapping=str(row.mapping_id),
        )
        if row.source["flags"] in {"HH", "LL"}:
            _issue(
                row.receipt,
                f"Critical instrument flag for {row.code}. Follow the facility's critical-result procedure.",
                "critical_source_flag",
                work,
            )
        expected = {a["definition_id"] for a in work.assays}
        posted = {
            str(i)
            for i in SourceAnalyte.objects.filter(
                run=row.run,
                assignment=work,
                revision=work.revision,
                disposition="posted",
            ).values_list("mapping__definition_id", flat=True)
        }
        if (
            work.revision == row.revision
            and expected == posted
            and work.status in {"available", "sent", "acknowledged", "completed"}
        ):
            work.status = "completed"
            work.save(update_fields=["status"])
            Issue.objects.filter(assignment=work, code="partial_run", open=True).update(
                open=False, resolution="All assigned results received."
            )
        elif work.revision == row.revision:
            Issue.objects.get_or_create(
                device=work.device,
                assignment=work,
                code="partial_run",
                open=True,
                defaults={
                    "detail": "Partial run. Await the remaining assigned results before any repeat."
                },
            )


def process_receipt(receipt_id):
    if connection.in_atomic_block:
        raise RuntimeError(
            "Durable clinical writes must run outside a database transaction."
        )
    with serial("receipt/" + str(receipt_id)):
        receipt = Receipt.objects.select_related("device__gateway").get(pk=receipt_id)
        if (
            receipt.status != "pending"
            or not active(receipt.device)
            or receipt.device.gateway.revoked
        ):
            return receipt.status
        try:
            parsed = parse_result(receipt.profile, bytes(receipt.wire))
        except ProtocolError:
            _issue(
                receipt,
                "The instrument data does not match its approved profile. Check the selected host mode.",
            )
            receipt.status = "review"
            receipt.save(update_fields=["status"])
            return receipt.status
        # Serialize identity checks across receipts from the same device/run.
        with serial(f"run/{receipt.device_id}/{parsed['run_id']}"):
            return _process(receipt, parsed)


def _process(receipt, parsed):
    message, created = SourceMessage.objects.get_or_create(
        device=receipt.device,
        profile=receipt.profile,
        message_id=parsed["message_id"],
        defaults={"first_receipt": receipt},
    )
    duplicate = not created and message.first_receipt_id != receipt.pk
    if duplicate and message.first_receipt.digest == receipt.digest:
        receipt.status = "duplicate"
        receipt.metadata = {
            **receipt.metadata,
            "first_source_receipt": str(message.first_receipt_id),
        }
        receipt.save(update_fields=["status", "metadata"])
        return receipt.status
    fields = ("accession", "sample_kind", "specimen_type")
    run, _ = ParsedRun.objects.get_or_create(
        device=receipt.device,
        profile=receipt.profile,
        run_id=parsed["run_id"],
        defaults={f: parsed[f] for f in fields},
    )
    conflict = (
        duplicate
        or receipt.profile != receipt.device.profile
        or any(getattr(run, f) != parsed[f] for f in fields)
    )
    for source in parsed["analytes"]:
        row, _ = SourceAnalyte.objects.get_or_create(
            run=run, receipt=receipt, code=source["code"], defaults={"source": source}
        )
        if row.disposition != "pending":
            continue
        try:
            if conflict:
                raise NeedsReview(
                    "Analyzer message or run identity conflicts with earlier evidence. Compare both receipts."
                )
            if run.sample_kind != "patient":
                row.disposition = "control"
            else:
                _apply(row, parsed)
        except NotOrdered as exc:
            row.disposition, row.reason = "not_ordered", str(exc)
        except NeedsReview as exc:
            row.disposition, row.reason = "review", str(exc)
            _issue(receipt, row.reason)
        _finish(row)
    receipt.status = (
        "review"
        if SourceAnalyte.objects.filter(receipt=receipt, disposition="review").exists()
        else ("processed" if run.sample_kind == "patient" else "withheld")
    )
    receipt.save(update_fields=["status"])
    return receipt.status


def preview(row):
    detail = {
        "id": str(row.pk),
        "receipt_id": str(row.receipt_id),
        "code": row.code,
        "source": row.source,
        "disposition": row.disposition,
        "reason": row.reason,
        "original_value": row.original_value,
        "original_observation_id": str(row.original_observation_id)
        if row.original_observation_id
        else None,
        "observation_id": str(row.observation_id) if row.observation_id else None,
        "assignment_id": str(row.assignment_id) if row.assignment_id else None,
        "mapping_id": str(row.mapping_id) if row.mapping_id else None,
        "version": row.revision,
        "can_reprocess": False,
        "profile": row.receipt.profile,
        "review_note": row.review_note,
        "reviewed_by": row.reviewed_by.get_username() if row.reviewed_by_id else None,
        "reviewed_at": row.reviewed_at.isoformat() if row.reviewed_at else None,
    }
    if (
        row.disposition == "review"
        and row.run.sample_kind == "patient"
        and active(row.run.device)
    ):
        parsed = parse_result(row.receipt.profile, bytes(row.receipt.wire))
        message = SourceMessage.objects.get(
            device=row.run.device,
            profile=row.receipt.profile,
            message_id=parsed["message_id"],
        )
        consistent = (
            row.run.device.profile == row.receipt.profile
            and message.first_receipt_id == row.receipt_id
            and all(
                getattr(row.run, k) == parsed[k]
                for k in ("sample_kind", "accession", "specimen_type")
            )
        )
        try:
            if consistent and row.attempted_at:
                _readback(row, scoped(row.run.device.gateway.facility_id))
                detail["can_reprocess"] = row.disposition == "posted"
            elif consistent and row.source["status"] != "C":
                prepared = _prepare(row, parsed, allow_new=True)
                if prepared:
                    care, order, definition, _ = prepared
                    # Include the currently observed writable target in the decision digest.
                    reports = care.reports(identity(order)[2], order["id"])
                    unresolved = ReportWrite.objects.filter(
                        order_id=order["id"],
                        report_id__isnull=True,
                        attempted_at__isnull=False,
                    ).exists()
                    detail.update(
                        can_reprocess=not unresolved
                        and len(reports) <= 1
                        and all(r["status"] == "preliminary" for r in reports),
                        assignment_id=str(row.assignment_id),
                        mapping_id=str(row.mapping_id),
                        version=row.revision,
                        definition_id=definition["id"],
                        target_reports=[(r["id"], r["modified_date"]) for r in reports],
                    )
        except NeedsReview:
            pass
    detail["preview"] = hashlib.sha256(
        json.dumps(detail, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    return detail


def decide(row_id, digest, actor, note, action):
    with serial("case/" + str(row_id)):
        row = SourceAnalyte.objects.get(pk=row_id)
        actual = preview(row)
        if row.disposition not in {"review", "posted"} or digest != actual["preview"]:
            raise Conflict("The case changed. Refresh its preview.")
        # Preview may populate transient match information; only a fresh pending review may be committed.
        row.refresh_from_db()
        if row.disposition != "review":
            raise Conflict("This decision was already recorded.")
        if action == "reprocess":
            if not actual["can_reprocess"]:
                raise Conflict("Resolve the clinical discrepancy before posting.")
            parsed = parse_result(row.receipt.profile, bytes(row.receipt.wire))
            try:
                _apply(row, parsed, allow_new=True)
            except NeedsReview as exc:
                row.reason = str(exc)
                row.save()
                raise Conflict(
                    "Clinical checks changed. Preview this result again."
                ) from None
            if row.disposition != "posted":
                raise Conflict("The result needs clinical review.")
        else:
            row.disposition = (
                "amendment_documented"
                if action == "document_amendment"
                else "dismissed"
            )
        with transaction.atomic():
            row.reviewed_by, row.review_note, row.reviewed_at = (
                actor,
                note,
                timezone.now(),
            )
            _finish(row)
            audit(
                row.run.device.gateway,
                "clinical." + action,
                row.pk,
                device=row.run.device,
                actor=actor,
                preview=digest,
            )
            if not SourceAnalyte.objects.filter(
                receipt=row.receipt, disposition="review"
            ).exists():
                receipt = row.receipt
                receipt.status = (
                    "withheld"
                    if SourceAnalyte.objects.filter(receipt=receipt)
                    .exclude(disposition__in=["posted", "duplicate", "not_ordered"])
                    .exists()
                    else "processed"
                )
                receipt.save(update_fields=["status"])
                Issue.objects.filter(
                    receipt=receipt, code="clinical_review", open=True
                ).update(
                    open=False,
                    resolved_by=actor,
                    resolution="See the recorded analyte decision.",
                )
        return row.disposition
