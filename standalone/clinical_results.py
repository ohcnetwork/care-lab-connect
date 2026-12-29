"""Reconcile original wire evidence with stock CARE without retrying an uncertain write."""

import hashlib
import json
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID

from django.db import connection, transaction
from django.utils import timezone

from labconnect.protocol import ProtocolError, get_profile

from .activity_config import activity_change, activity_evidence, component_code
from .care_api import LOOKUP, CareUnavailable, CareWriteRejected, order_in_scope
from .clinical import (
    SHARED_VISITS,
    approvals,
    forget_reads,
    identity,
    lookup,
    may_post,
    observation_matches,
    scoped,
    shared_reads,
    specimen_matches,
    sync_device,
    valid_order,
)
from .clinical_models import (
    ParsedRun,
    ReportWrite,
    SourceAnalyte,
    SourceMessage,
    TubeLink,
)
from .models import (
    Assignment,
    AssignmentRevision,
    Issue,
    Mapping,
    Receipt,
    parse_for,
    parse_problem,
)
from .result_types import UNIT_CHANGED, post_value
from .services import Conflict, active, audit


class NeedsReview(Exception):
    """Only safe, operator-facing reasons belong in this exception."""


class NotOrdered(NeedsReview):
    """A mapped value that no current order on this tube asks for.

    Full-panel analyzers report every assay on each run. A value outside the
    ordered tests is kept as evidence but posted nowhere and needs no review.
    Paths that may not set values aside treat it as an ordinary review.
    """


@contextmanager
def serial(key, busy=""):
    # A session lock serializes this installation's workers across autocommit
    # boundaries. Database transactions never span an outbound clinical POST.
    # With busy, refuse instead of waiting when the lock is already held.
    ident = int.from_bytes(
        hashlib.sha256(str(key).encode()).digest()[:8], "big", signed=True
    )
    with connection.cursor() as cursor:
        cursor.execute(f"SELECT pg_{'try_' if busy else ''}advisory_lock(%s)", [ident])
        if busy and not cursor.fetchone()[0]:
            raise Conflict(busy)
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


# Held before this release; still retried so those results are not stranded.
TUBE_UNKNOWN = (
    "The tube is unknown or matches more than one sample. Check its sample ID in CARE."
)
# Hold reasons a later lookup can clear: CARE may get the tube, the access or the fix.
TUBE_RETRY = {
    TUBE_UNKNOWN,
    # Earlier wording of the absent, shared and refused lookups.
    "CARE has no specimen with this sample ID. Check the ID on the tube, and that the sample was collected in CARE.",
    "Several specimens in CARE share this sample ID and none is on an order Lab Connect can see. Give each tube its own sample ID in CARE.",
    "The sample is in CARE but the Lab Connect service account can't read it. Add the lab's organisation to the patient's encounter, or put the order's location under the lab's organisation.",
    "CARE has no specimen with this sample ID yet (will retry). If it stays held, check the ID on the tube and that the sample was collected in CARE.",
    "Several CARE specimens share this sample ID, and none is on an order Lab Connect can see. Give each tube its own sample ID in CARE.",
    "CARE refused the lookup (403). Check the Lab Connect service account's role on the department of the patient's encounter, or add the lab's organisation to the encounter.",
    "This sample ID belongs to a specimen at another CARE facility.",
    "CARE found the specimen but Lab Connect can't read its order. Check the order still exists and the service account can read it.",
    "CARE's specimen for this sample ID is not on its order exactly once. Check the specimen and order in CARE.",
    "This sample ID is on more than one patient visit in CARE. Give each patient's tube its own sample ID in CARE, then resolve this issue.",
    SHARED_VISITS,
    *(text for key, text in LOOKUP.items() if key not in {"short", "blocked"}),
}
TUBE_RETRY_WINDOW = timedelta(hours=24)


def _match(row, parsed, allow_new):
    dev = row.run.device
    if (
        row.code in dev.ignored_codes
        and not Mapping.objects.filter(
            device=dev, direction="result", source_code=row.code
        ).exists()
    ):
        raise NotOrdered(
            "Set to Ignore in Settings, step 3 of this analyzer. Kept as an analyzer record only."
        )
    care = scoped(dev.gateway.facility_id)
    pairs, reason = lookup(dev, row.run.accession)
    if not pairs:
        raise NeedsReview(reason)
    test_copy = row.receipt.metadata.get("test_copy") is True
    sync_device(dev, accession=pairs[0][1]["accession_identifier"], test_copy=test_copy)
    # One sample ID can carry several orders; each value goes to the one that asked for it.
    tubes = {tube["id"]: (owner, tube) for owner, tube in pairs}
    candidates = Assignment.objects.filter(device=dev, specimen_id__in=list(tubes))
    if parsed.get("work_id"):
        try:
            candidates = candidates.filter(pk=UUID(parsed["work_id"]))
        except ValueError:
            raise NeedsReview(
                "The order reference sent back by the analyzer does not match this order."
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
                    "Not ordered for this tube. Kept as an analyzer record only."
                )
        for owner, tube in pairs:
            # The sync above read this panel already, so this is no extra CARE call.
            if valid_order(owner, owner, tube) and order_in_scope(owner):
                if changed := activity_change(dev, care.panel(owner)):
                    raise NeedsReview(changed)
        if not Mapping.objects.filter(
            device=dev, direction="result", source_code=row.code
        ).exists():
            raise NeedsReview(
                "This analyzer test has no CARE match. In Settings, open this analyzer, step 3, and match it or tick Ignore. After matching, press Preview result here to send this value."
            )
        raise NeedsReview(
            "Lab Connect did not find one open order for this test. In CARE, check that the order is active, its report is not signed, and the specimen is the right type. Then press Retry this sample now."
        )
    work, assay, mapped = matches[0]
    owner, tube = tubes[str(work.specimen_id)]
    row.assignment, row.revision = work, work.revision
    row.mapping = Mapping.objects.get(
        device=dev,
        pk=mapped["id"],
        direction="result",
        definition_id=assay["definition_id"],
    )
    if not allow_new and row.mapping.created_at > row.receipt.captured_at:
        raise NeedsReview(
            "This test was matched in Settings after the result arrived. Press Preview result, check the value, then send it to CARE."
        )
    # A test copy replays a stored result, so the order was never sent to the analyzer.
    eligible = (
        {"available", "completed"}
        if work.mode == "results"
        else {"sent", "acknowledged", "completed"}
    ) | ({"available"} if test_copy else set())
    if work.status not in eligible:
        raise NeedsReview(
            "At the bench, confirm the order version and that the analyzer accepted the order."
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
    if (
        not linked
        or not valid_order(order, owner, tube)
        or not may_post(dev, test_copy)
    ):
        raise NeedsReview(
            "The CARE order was cancelled or completed, or its specimen is not marked collected. Check both in CARE, then press Retry this sample now."
        )
    if datetime.fromisoformat(order["created_date"]) > row.receipt.captured_at:
        raise NeedsReview(
            "This order was made in CARE after the sample was run, so its result is not sent. Check the name on the tube, enter the value in CARE by hand, then dismiss it here."
        )
    panel = care.panel(order)
    defs = [
        d
        for d in (panel or {}).get("observation_result_requirements", [])
        if d["id"] == assay["definition_id"]
        and (d.get("facility") or {}).get("id") == care.facility
    ]
    if len(defs) != 1 or defs[0].get("status") != "active":
        raise NeedsReview("This result is no longer an active part of the CARE test.")
    return care, order, defs[0]


def _target(definition, mapping):
    """The definition itself, or the component this mapping was approved for."""
    if not definition.get("component"):
        return definition
    found = [
        c
        for c in definition["component"]
        if component_code(c) == mapping.component_code
    ]
    if len(found) != 1 or not mapping.component_code:
        raise NeedsReview(
            "The approved component is no longer part of this CARE test result."
        )
    return found[0]


def _value(row, definition):
    target = _target(definition, row.mapping)
    source = row.source
    flags = {
        f
        for a in get_profile(row.receipt.profile)["assays"]
        if a["code"] == row.code
        for f in a["flags"]
    }
    if source["flags"] and source["flags"] not in flags:
        raise NeedsReview(
            "The analyzer put a flag on this value that Lab Connect does not know. Check it on the analyzer. If the value is good, enter it in CARE by hand, then dismiss it here."
        )
    if source["unit"] != row.mapping.unit:
        raise NeedsReview(UNIT_CHANGED)
    value, reason = post_value(definition["title"], target, source)
    if reason:
        raise NeedsReview(reason)
    return value


def _previous(care, order, definition_id):
    previous = []
    for report in order.get("diagnostic_reports") or []:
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
    reports = order.get("diagnostic_reports") or []
    if any(r["status"] == "final" for r in reports):
        raise NeedsReview(SIGNED)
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
            "The CARE report found does not match the one Lab Connect created."
        )
    if not anchor.report_id:
        anchor.report_id = report["id"]
        anchor.save(update_fields=["report_id"])
    return report


def _slot(row, order):
    """A repeat gets its own report; every other value goes to its order's report."""
    return row.assignment_id if row.assignment.parent_id else order["id"]


def _report(care, order, row):
    patient = identity(order)[2]
    slot = _slot(row, order)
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
        raise NeedsReview(
            "In CARE, this test is set up with more than one report code. Ask a CARE administrator to keep only one, then press Retry this sample now."
        )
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
    # The order now lists the new report: read it again before any value goes in.
    current = care.order(order["id"])
    if not current:
        raise NeedsReview(
            "The CARE order or specimen changed before posting. Press Retry this sample now."
        )
    return _matching_report(care, current, anchor, marker)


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
            "The intended CARE report changed. Check what was saved in CARE."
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
        "Lab Connect could not confirm that CARE saved this value, and will not send it again. Open the CARE report. If the value is missing, enter it by hand. Then dismiss it here."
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
            raise NeedsReview(CORRECTED)
    care, order, definition = _match(row, parsed, allow_new)
    previous = _previous(care, order, definition["id"])
    _save_original(row, previous)
    if row.source["status"] == "C":
        raise NeedsReview(CORRECTED)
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
            raise NeedsReview(ALREADY_THERE)
    if any(r["status"] == "final" for r in order.get("diagnostic_reports", [])):
        raise NeedsReview(SIGNED)
    return care, order, definition, _value(row, definition)


def _current_work(row, panel, tube, order):
    work = Assignment.objects.select_related("device__gateway").get(
        pk=row.assignment_id
    )
    approval = activity_evidence(work.device, panel) if panel else None
    valid_selection = approval is not None and any(
        a["definition_id"] == str(row.mapping.definition_id)
        and a.get("activity_approval") == approval
        for a in work.assays
    )
    if (
        not valid_selection
        or not order_in_scope(order)
        or not specimen_matches(panel, tube)
        or work.revision != row.revision
        or work.status not in {"available", "sent", "acknowledged", "completed"}
        or work.device.gateway.revoked
        or not may_post(work.device, row.receipt.metadata.get("test_copy") is True)
    ):
        raise NeedsReview(
            "The lab PC, analyzer or worklist entry changed before posting to CARE. Press Retry this sample now."
        )
    targets = [
        d
        for d in panel.get("observation_result_requirements") or []
        if d["id"] == str(row.mapping.definition_id)
    ]
    mapped = (
        approvals(work.device, panel, targets[0], tube) if len(targets) == 1 else None
    )
    if not mapped or str(row.mapping_id) not in {
        m["id"] for m in mapped["result_mappings"]
    }:
        raise NeedsReview(
            "The approved test match changed before posting to CARE. Press Retry this sample now."
        )


def _fresh_target(care, order, definition, row, components=()):
    fresh = [
        pair
        for pair in lookup(row.run.device, row.run.accession)[0]
        if pair[1]["id"] == str(row.assignment.specimen_id)
    ]
    if not fresh:
        raise NeedsReview(
            "The sample changed before posting. Check the sample ID in CARE, then press Retry this sample now."
        )
    owner, tube = fresh[0]
    current_order = owner if owner["id"] == order["id"] else care.order(order["id"])
    if (
        not current_order
        or not valid_order(current_order, owner, tube)
        or current_order.get("modified_date") != order.get("modified_date")
    ):
        raise NeedsReview(
            "The CARE order or specimen changed before posting. Press Retry this sample now."
        )
    available_panel = care.panel(current_order)
    for member in (row, *components):
        _current_work(member, available_panel, tube, current_order)
    eligible_definitions = (available_panel or {}).get(
        "observation_result_requirements"
    ) or []
    if (available_panel or {}).get(
        "status"
    ) != "active" or definition not in eligible_definitions:
        raise NeedsReview(
            "The ordered test changed in CARE before posting. Press Retry this sample now."
        )
    return current_order


def _components(row, parsed, allow_new, definition):
    """Prepare the sibling rows that fill the other components of one observation."""
    codes = {
        m["code"]
        for a in row.assignment.assays
        if a["definition_id"] == definition["id"]
        for m in a["result_mappings"]
    }
    siblings = list(
        SourceAnalyte.objects.filter(receipt=row.receipt, code__in=codes).exclude(
            pk=row.pk
        )
    )
    if len(siblings) != len(codes) - 1 or any(
        s.disposition != "pending" or s.attempted_at for s in siblings
    ):
        raise NeedsReview(
            f"Not every component of {definition['title']} is ready in this message. Review the components together."
        )
    prepared = []
    for sibling in siblings:
        found = _prepare(sibling, parsed, allow_new)
        if (
            not found
            or found[2] != definition
            or (sibling.assignment_id, sibling.revision)
            != (row.assignment_id, row.revision)
        ):
            raise NeedsReview(
                f"The components of {definition['title']} do not belong to one current order."
            )
        prepared.append((sibling, found[3]))
    return prepared


def _source_note(row):
    return (
        f"Lab Connect source {row.pk}. Instrument flag {row.source['flags'] or 'unreported'}. "
        f"Source interval {row.source['reference_range'] or 'unreported'}. Source status {row.source['status']}."
    )


CORRECTED = "The analyzer sent a corrected value, so it was not sent to CARE. Compare the two. If CARE is wrong, correct it there by the laboratory amendment procedure, then record that here."
SIGNED = "The CARE report for this order is already signed, so nothing was changed. Compare it with this value. If the report is wrong, correct it in CARE by the laboratory amendment procedure."
ALREADY_THERE = "CARE already has a value for this test, so this one was not sent. Compare the two. If CARE is right, dismiss this one. If CARE is wrong, correct it in CARE by hand first."
REJECTED = "CARE refused this value and saved nothing. Lab Connect will not send it again. Check the value, enter it in CARE by hand, then dismiss it here."


@dataclass(eq=False)
class _Plan:
    """One CARE observation ready to post: its row, the rows of its other components,
    and the CARE state it was checked against."""

    row: SourceAnalyte
    members: list
    care: object
    order: dict
    definition: dict
    expected: dict
    body: dict


def _plan(row, parsed, allow_new):
    """Check one value and build its CARE observation. Nothing is written yet."""
    prepared = _prepare(row, parsed, allow_new)
    if not prepared:
        return None
    care, order, definition, value = prepared
    note, siblings, components = _source_note(row), [], None
    if definition.get("component"):
        siblings = _components(row, parsed, allow_new, definition)
        # One CARE observation carries every component; the parent holds no value.
        note = f"Lab Connect source {row.pk}. Components of {definition['title']}."
        components = [
            {
                "code": {
                    k: v
                    for k, v in _target(definition, member.mapping)["code"].items()
                    if k in {"system", "version", "code", "display"}
                },
                "value": member_value,
                "note": _source_note(member),
            }
            for member, member_value in sorted(
                [(row, value), *siblings],
                # Same order as the CARE definition lists its components.
                key=lambda m: [
                    component_code(c) for c in definition["component"]
                ].index(m[0].mapping.component_code),
            )
        ]
        value = {}
    effective = row.source["instrument_time"] or row.receipt.captured_at.isoformat()
    expected = {
        "note": note,
        "value": value,
        "definition_id": definition["id"],
        "value_type": definition["permitted_data_type"],
        "effective_datetime": effective,
        **({"components": components} if components else {}),
    }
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
            **({"component": components} if components else {}),
        },
    }
    return _Plan(row, [s for s, _ in siblings], care, order, definition, expected, body)


def _recheck(care, order, plans, held):
    """The checks right before a write, for each value not yet held."""
    current = None
    for plan in plans:
        if plan in held:
            continue
        try:
            current = _fresh_target(
                care, order, plan.definition, plan.row, plan.members
            )
        except NeedsReview as exc:
            held[plan] = exc
    return current


def _write(care, patient, report_id, plans):
    """Send every value in one upsert. If CARE refuses one, send the rest alone, so a
    bad value holds only itself. Returns the plans CARE refused."""
    try:
        care.write_observations(patient, report_id, [p.body for p in plans])
        return set()
    except CareUnavailable:
        return set()  # Unknown outcome: the readback settles it.
    except CareWriteRejected:
        if len(plans) == 1:
            return set(plans)
    # CARE keeps the values it saved before the one it refused: never send those twice.
    kept = {
        o.get("note")
        for o in (care.report(patient, report_id) or {}).get("observations", [])
    }
    rejected = set()
    for plan in plans:
        if plan.expected["note"] in kept:
            continue
        try:
            care.write_observations(patient, report_id, [plan.body])
        except CareWriteRejected:
            rejected.add(plan)
        except CareUnavailable:
            pass
    return rejected


def _post(plans):
    """Post one report's values: check CARE again under the order lock, then write
    them all in one upsert and read them back. Returns {plan: why it is held}."""
    if connection.in_atomic_block:
        raise RuntimeError("Commit clinical write evidence before contacting CARE.")
    care, order, first = plans[0].care, plans[0].order, plans[0].row
    held = {}
    with serial("order/" + order["id"]):
        try:
            # A remote writer could have acted since planning; read CARE again.
            forget_reads()
            current = _recheck(care, order, plans, held)
            if not current:
                return held
            report = _report(care, current, first)
            current = _recheck(care, order, plans, held)
            live = [p for p in plans if p not in held]
            if not current or not live:
                return held
            report = care.report(identity(current)[2], report["id"])
            if (
                not _report_identity(report, current)
                or report["status"] != "preliminary"
            ):
                raise NeedsReview(
                    "The CARE report changed before posting. Press Retry this sample now."
                )
            targets = set()
            for plan in live:
                existing = [
                    o
                    for o in report.get("observations", [])
                    if (o.get("observation_definition") or {}).get("id")
                    == plan.definition["id"]
                ]
                if existing:
                    _save_original(plan.row, [(report, o) for o in existing])
                    held[plan] = NeedsReview(
                        "A result now exists in the selected CARE report. Compare it before posting."
                    )
                elif plan.definition["id"] in targets:
                    held[plan] = NeedsReview(ALREADY_THERE)
                targets.add(plan.definition["id"])
            live = [p for p in live if p not in held]
            if not live:
                return held
            patient, now = identity(order)[2], timezone.now()
            with transaction.atomic():
                for plan in live:
                    for member in (plan.row, *plan.members):
                        member.report_id, member.patient_id = report["id"], patient
                        member.expected, member.attempted_at = plan.expected, now
                        member.save()
            rejected = _write(care, patient, report["id"], live)
            for plan in live:
                try:
                    for member in (plan.row, *plan.members):
                        _readback(member, care)
                except NeedsReview as exc:
                    held[plan] = NeedsReview(REJECTED) if plan in rejected else exc
        except NeedsReview as exc:
            for plan in plans:
                held.setdefault(plan, exc)
    return held


def _apply(row, parsed, allow_new=False):
    """Post one value now, as a clinical review decision does."""
    if row.attempted_at:
        _readback(row, scoped(row.run.device.gateway.facility_id))
        return
    plan = _plan(row, parsed, allow_new)
    if plan and (held := _post([plan])):
        raise held[plan]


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
                f"Critical analyzer flag for {row.code}. Follow the facility's critical-result procedure.",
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
                    "detail": f"Sample {work.accession}: some ordered tests have not reached CARE. Look for the sample in Clinical review. If nothing is on hold there, check that the analyzer finished all its tests."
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
            or not may_post(receipt.device, receipt.metadata.get("test_copy") is True)
            or receipt.device.gateway.revoked
        ):
            return receipt.status
        try:
            parsed = parse_for(receipt.device, receipt.profile, bytes(receipt.wire))
        except ProtocolError as exc:
            _issue(
                receipt,
                parse_problem(
                    receipt.wire,
                    exc,
                    "The result was cut short or is not in the format this analyzer model sends, so it did not go to CARE. Check that the analyzer’s LIS settings were not changed, then send the result again from the analyzer.",
                ),
            )
            receipt.status = "review"
            receipt.save(update_fields=["status"])
            return receipt.status
        # Serialize identity checks across receipts from the same device/run.
        with serial(f"run/{receipt.device_id}/{parsed['run_id']}"), shared_reads():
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
    # Create every row first: the components of one observation post together.
    rows = [
        SourceAnalyte.objects.get_or_create(
            run=run, receipt=receipt, code=source["code"], defaults={"source": source}
        )[0]
        for source in parsed["analytes"]
    ]
    # Check every value first, then post each report's values together.
    plans, claimed = [], set()
    for row in rows:
        row.refresh_from_db()
        if row.disposition != "pending" or row.pk in claimed:
            continue
        try:
            if conflict:
                raise NeedsReview(
                    "This message does not agree with an earlier one from the analyzer. Compare the value on the analyzer with CARE. If CARE is missing the right value, enter it by hand, then dismiss it here."
                )
            if run.sample_kind != "patient":
                row.disposition = "control"
            elif row.attempted_at:
                _readback(row, scoped(row.run.device.gateway.facility_id))
            elif plan := _plan(row, parsed, False):
                plans.append(plan)
                claimed.update(member.pk for member in plan.members)
                continue
        except NotOrdered as exc:
            row.disposition, row.reason = "not_ordered", str(exc)
        except NeedsReview as exc:
            row.disposition, row.reason = "review", str(exc)
            _issue(receipt, row.reason)
        _finish(row)
    reports = {}
    for plan in plans:
        key = (plan.order["id"], str(_slot(plan.row, plan.order)))
        reports.setdefault(key, []).append(plan)
    for group in reports.values():
        held = _post(group)
        for plan in group:
            for member in (plan.row, *plan.members):
                if plan in held:
                    member.disposition, member.reason = "review", str(held[plan])
                    _issue(receipt, member.reason)
                _finish(member)
    held = SourceAnalyte.objects.filter(receipt=receipt, disposition="review")
    if held.filter(reason=LOOKUP["absent"]).exists():
        _auto_numbered(receipt, run)
    receipt.status = (
        "review"
        if held.exists()
        else ("processed" if run.sample_kind == "patient" else "withheld")
    )
    metadata = {
        k: v
        for k, v in receipt.metadata.items()
        if k not in {"tube_retries", "retry_at"}
    }
    # The tube may reach CARE late, or CARE may have failed the lookup: look again with back-off.
    tries = int(receipt.metadata.get("tube_retries", 0))
    if (
        held.exists()
        and not held.exclude(reason__in=TUBE_RETRY).exists()
        and timezone.now() - receipt.received_at < TUBE_RETRY_WINDOW
    ):
        metadata.update(
            tube_retries=tries + 1,
            retry_at=(
                timezone.now() + timedelta(minutes=min(60, 2**tries))
            ).isoformat(),
        )
    Issue.objects.filter(
        receipt=receipt, code="clinical_review", detail__in=TUBE_RETRY, open=True
    ).exclude(detail__in=held.values("reason")).update(
        open=False, resolution="A later CARE lookup no longer gives this reason."
    )
    receipt.metadata = metadata
    receipt.save(update_fields=["status", "metadata"])
    return receipt.status


AUTO_NUMBERED = "Sample IDs look auto-numbered: enter or scan the CARE sample ID on the analyzer (ADX-340: next-sample-ID setting Manual Entry; AutoChem: overwrite Sample ID on Sample Register)."


def _auto_numbered(receipt, run):
    """Warn once when unknown sample IDs from one analyzer count up minutes apart."""
    if not (run.accession.isascii() and run.accession.isdigit()):
        return
    near = SourceAnalyte.objects.filter(
        run__device=run.device,
        disposition="review",
        reason=LOOKUP["absent"],
        receipt__received_at__gte=receipt.received_at - timedelta(minutes=15),
        receipt__received_at__lte=receipt.received_at + timedelta(minutes=15),
    ).values_list("run__accession", flat=True)
    ids = {int(a) for a in near if a.isascii() and a.isdigit()}
    low = high = int(run.accession)
    while low - 1 in ids:
        low -= 1
    while high + 1 in ids:
        high += 1
    if high - low >= 2:
        Issue.objects.get_or_create(
            device=run.device, code="auto_numbered_ids", detail=AUTO_NUMBERED, open=True
        )


def retry_unknown_tube(receipt_id, any_reason=False):
    """Put held results back through processing: by default only those whose tube was unknown."""
    with serial("receipt/" + str(receipt_id)):
        receipt = Receipt.objects.get(pk=receipt_id)
        if receipt.status != "review" or not (
            any_reason or "tube_retries" in receipt.metadata
        ):
            return receipt.status
        held = SourceAnalyte.objects.filter(receipt=receipt, disposition="review")
        with transaction.atomic():
            # A value CARE refused is never sent again, so its reason stays.
            (
                held.exclude(reason=REJECTED)
                if any_reason
                else held.filter(reason__in=TUBE_RETRY)
            ).update(disposition="pending", reason="")
            receipt.status = "pending"
            receipt.save(update_fields=["status"])
    return process_receipt(receipt_id)


def retry_sample(device, accession, actor):
    """Re-run matching for every held result of one sample, as the worker's retry does."""
    held = SourceAnalyte.objects.filter(
        run__device=device, run__accession=accession, disposition="review"
    )
    ids = list(held.values_list("pk", flat=True))
    if not ids:
        raise Conflict("No results from this sample are on hold.")
    if not active(device) or device.gateway.revoked:
        raise Conflict("This analyzer is not posting results now.")
    busy = "This sample is already being retried. Refresh in a moment."
    with serial(f"sample/{device.pk}/{accession}", busy):
        for receipt_id in set(held.values_list("receipt_id", flat=True)):
            retry_unknown_tube(receipt_id, any_reason=True)
            Issue.objects.filter(
                receipt_id=receipt_id, code="clinical_review", open=True
            ).exclude(
                detail__in=SourceAnalyte.objects.filter(
                    receipt_id=receipt_id, disposition="review"
                ).values("reason")
            ).update(
                open=False,
                resolution="A later CARE lookup no longer gives this reason.",
            )
        after = SourceAnalyte.objects.filter(pk__in=ids)
        outcome = {
            "posted": after.filter(disposition="posted").count(),
            "held": after.filter(disposition="review").count(),
        }
        audit(
            device.gateway,
            "clinical.retry_sample",
            device.pk,
            device=device,
            actor=actor,
            accession=accession,
            tried=len(ids),
            **outcome,
        )
    return outcome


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
        "reprocess_blocked": "",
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
        parsed = parse_for(
            row.receipt.device, row.receipt.profile, bytes(row.receipt.wire)
        )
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
            if row.reason == REJECTED:
                detail["reprocess_blocked"] = "CARE refused this value."
            elif consistent and row.attempted_at:
                _readback(row, scoped(row.run.device.gateway.facility_id))
                detail["can_reprocess"] = row.disposition == "posted"
            elif not consistent:
                detail["reprocess_blocked"] = (
                    "This analyzer message or run conflicts with an earlier one."
                )
            elif row.source["status"] == "C":
                detail["reprocess_blocked"] = (
                    "This is a correction. Use the laboratory amendment procedure."
                )
            elif not (prepared := _prepare(row, parsed, allow_new=True)):
                detail["reprocess_blocked"] = "CARE already has this exact result."
            elif prepared[2].get("component"):
                # shortcut: a component result in review is entered in CARE by hand; add group reprocessing if this is common.
                detail["reprocess_blocked"] = (
                    "This test is part of a group result. Enter it in CARE by hand."
                )
            else:
                care, order, definition, _ = prepared
                # Include the currently observed writable target in the decision digest.
                reports = care.reports(identity(order)[2], order["id"])
                unresolved = ReportWrite.objects.filter(
                    order_id=order["id"],
                    report_id__isnull=True,
                    attempted_at__isnull=False,
                ).exists()
                blocked = (
                    "An earlier write to this CARE order is unresolved. Check the order in CARE."
                    if unresolved
                    else "The CARE order already has more than one report or a report that is no longer preliminary."
                    if len(reports) > 1
                    or any(r["status"] != "preliminary" for r in reports)
                    else ""
                )
                detail.update(
                    can_reprocess=not blocked,
                    reprocess_blocked=blocked,
                    assignment_id=str(row.assignment_id),
                    mapping_id=str(row.mapping_id),
                    version=row.revision,
                    definition_id=definition["id"],
                    target_reports=[(r["id"], r["modified_date"]) for r in reports],
                )
        except NeedsReview as exc:
            detail["reprocess_blocked"] = str(exc)
    elif row.disposition == "review":
        detail["reprocess_blocked"] = (
            "The analyzer is not live or this is not a patient sample."
        )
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
            parsed = parse_for(
                row.receipt.device, row.receipt.profile, bytes(row.receipt.wire)
            )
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
                    resolution="See the recorded result decision.",
                )
        return row.disposition
