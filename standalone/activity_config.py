"""Bind a qualified instrument to versioned facility CARE catalog requirements."""

import hashlib
import json
from functools import lru_cache
from importlib import resources

from django.db import connection
from django.db.models import Q
from django.utils import timezone
from django.utils.crypto import salted_hmac
from rest_framework import serializers
from rest_framework.exceptions import ValidationError

from labconnect.inputs import Input
from labconnect.protocol import get_profile

from .models import (
    ActivityBinding,
    Issue,
    Mapping,
    SpecimenAlias,
    care_specimens,
    recent_results,
)
from .result_types import describe, matches, unsupported
from .services import Conflict, audit


class ActivityRef(Input):
    id = serializers.UUIDField()
    slug = serializers.CharField(max_length=255)


class AssayChoice(Input):
    definition_id = serializers.UUIDField()
    component_code = serializers.CharField(
        max_length=100, required=False, allow_blank=True, default=""
    )
    source_code = serializers.CharField(max_length=80)


# The operator's answer for a CARE observation this analyzer does not report (calculated, other bench).
MANUAL = "not-from-this-machine"


class SpecimenChoice(Input):
    care_code = serializers.CharField(max_length=100)
    specimen = serializers.CharField(max_length=100)


class SelectionInput(Input):
    activities = ActivityRef(many=True, allow_empty=True, max_length=50)
    overrides = AssayChoice(many=True, required=False, max_length=300)
    specimens = SpecimenChoice(many=True, required=False, max_length=20)

    def validate(self, data):
        for key, identity in [
            ("activities", lambda r: r["id"]),
            ("overrides", lambda r: row_key(r["definition_id"], r["component_code"])),
            ("specimens", lambda r: r["specimen"]),
        ]:
            rows = data.get(key, [])
            if len(rows) != len({identity(row) for row in rows}):
                raise ValidationError(f"Each entry in {key} must be unique.")
        return data


class ApprovalInput(SelectionInput):
    expected_revision = serializers.IntegerField(min_value=0)
    preview_token = serializers.RegexField(r"^[a-f0-9]{64}$")


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def _hash(value):
    return hashlib.sha256(_json(value).encode()).hexdigest()


def _coding(value):
    value = value or {}
    return [value.get("system", ""), value.get("code", ""), value.get("version", "")]


def row_key(definition_id, component_code=""):
    # One approval row per definition, or per component of a multi-value definition.
    return f"{definition_id}|{component_code}" if component_code else str(definition_id)


def component_code(component):
    return _coding((component or {}).get("code"))[1]


def observation_signature(d):
    signature = [
        d.get("id"),
        d.get("version"),
        d.get("status"),
        _coding(d.get("code")),
        d.get("permitted_data_type"),
        _coding(d.get("permitted_unit")),
        _coding(d.get("method")),
        (d.get("facility") or {}).get("id"),
    ]
    if d.get("component"):
        # Appended only when present so single-value fingerprints stay unchanged.
        signature.append(
            [
                [
                    _coding(c.get("code")),
                    c.get("permitted_data_type"),
                    _coding(c.get("permitted_unit")),
                ]
                for c in d["component"]
            ]
        )
    return signature


def panel_fingerprint(panel):
    observations = [
        observation_signature(d)
        for d in panel.get("observation_result_requirements") or []
    ]
    specimens = [
        [
            d.get("id"),
            d.get("version"),
            d.get("status"),
            _coding(d.get("type_collected")),
            d.get("type_tested"),
        ]
        for d in panel.get("specimen_requirements") or []
    ]
    return _hash(
        [
            panel.get("id"),
            panel.get("slug"),
            panel.get("version"),
            panel.get("status"),
            panel.get("classification"),
            panel.get("kind"),
            sorted(observations, key=_json),
            sorted(specimens, key=_json),
        ]
    )


def current_bindings(device):
    return device.activity_bindings.filter(retired_at__isnull=True).order_by("slug")


def current_approvals(device):
    return (
        Mapping.objects.filter(device=device)
        .order_by("direction", "source_code", "specimen_type", "method", "-version")
        .distinct("direction", "source_code", "specimen_type", "method")
    )


def ownership_lock(tenant, facility):
    key = hashlib.sha256(f"activity-owner/{tenant}/{facility}".encode()).digest()[:8]
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT pg_advisory_xact_lock(%s)",
            [int.from_bytes(key, "big", signed=True)],
        )


def owners(gateway, activity_ids):
    return ActivityBinding.objects.filter(
        device__gateway__tenant=gateway.tenant,
        device__gateway__facility_id=gateway.facility_id,
        device__gateway__revoked=False,
        activity_id__in=activity_ids,
        retired_at__isnull=True,
    ).select_related("device__gateway")


def rotate_allowed(gateway):
    if not gateway.revoked:
        return
    held = ActivityBinding.objects.filter(
        device__gateway=gateway, retired_at__isnull=True
    ).values_list("activity_id", flat=True)
    conflict = owners(gateway, held).first()
    if conflict:
        raise Conflict(
            f"{conflict.title} is now assigned to {conflict.device.name} on {conflict.device.gateway.name}. Clear the retired machine’s selection before re-enrolling this gateway."
        )


def activity_slugs(device):
    return list(current_bindings(device).values_list("slug", flat=True))


def _binding(device, panel):
    """The saved approval of this panel, unless CARE has changed the panel since."""
    if not panel or not panel.get("id") or not device.activity_revision:
        return None
    return (
        current_bindings(device)
        .filter(
            activity_id=panel["id"],
            slug=panel.get("slug"),
            fingerprint=panel_fingerprint(panel),
        )
        .first()
    )


def activity_change(device, panel):
    """Why the saved approval of this CARE activity no longer holds, or "" if it does."""
    if not panel:
        return ""
    binding = (
        current_bindings(device)
        .filter(Q(activity_id=panel["id"]) | Q(slug=panel.get("slug", "")))
        .first()
    )
    if not binding or _binding(device, panel):
        return ""
    defs = panel.get("observation_result_requirements") or []
    approved = {key.partition("|")[0] for key in binding.assays}
    added = [d.get("title") or d["id"] for d in defs if d["id"] not in approved]
    current = {d["id"] for d in defs}
    removed = sorted(
        a.get("source_code") or "a test entered in CARE"
        for key, a in binding.assays.items()
        if key.partition("|")[0] not in current
    )
    changes = (("added", added), ("removed", removed))
    named = "; ".join(f"{k}: {', '.join(v)}" for k, v in changes if v)
    counted = ", ".join(f"{len(v)} {k}" for k, v in changes if v)
    for what in (named, counted):
        reason = (
            f"The {binding.title} test changed in CARE "
            f"({f'observations {what}' if what else 'its observation details changed'}). "
            "Check and save its tests again: Settings, open the analyzer, step 3."
        )
        # Hold reasons are stored in 240 characters.
        if len(reason) <= 240:
            return reason
    return f"The {binding.title[:120]} test changed in CARE. Check and save its tests again: Settings, open the analyzer, step 3."


def activity_evidence(device, panel):
    binding = _binding(device, panel)
    return str(binding.pk) if binding else None


def manual_definitions(device, panel):
    """CARE definitions the operator marked as entered in CARE, not sent by this machine."""
    binding = _binding(device, panel)
    if not binding:
        return set()
    marked = {k.partition("|")[0] for k, a in binding.assays.items() if a.get("manual")}
    sent = {
        k.partition("|")[0] for k, a in binding.assays.items() if not a.get("manual")
    }
    return marked - sent


def activity_mapping_ids(device, panel, definition_id):
    binding = _binding(device, panel)
    did = str(definition_id)
    return [
        mapping_id
        for key, assay in (binding.assays if binding else {}).items()
        if key == did or key.startswith(did + "|")
        for mapping_id in assay.get("mapping_ids", [])
    ]


def _summary(row):
    return {key: row[key] for key in ("id", "slug", "title", "version")}


def bound_summary(device):
    return [
        {"id": str(b.activity_id), "slug": b.slug, "title": b.title}
        for b in current_bindings(device)
    ]


@lru_cache
def clinical_codes():
    return json.loads(
        resources.files("profiles")
        .joinpath("reference-clinical-codings.json")
        .read_text()
    )


def get_activities(facility, title):
    from .clinical import scoped

    needle = title.strip().casefold()
    return [
        _summary(row)
        for row in scoped(facility).activities(title)
        if needle in row["title"].casefold()
    ]


def _load_panel(care, ref):
    panel = care.panel_by_slug(ref["slug"])
    if (
        not panel
        or panel.get("id") != str(ref["id"])
        or panel.get("slug") != ref["slug"]
        or panel.get("status") != "active"
        or panel.get("classification") != "laboratory"
        or panel.get("kind") != "service_request"
    ):
        raise ValidationError(
            "Select an active laboratory activity from this CARE facility."
        )
    specimens = []
    for item in panel.get("specimen_requirements") or []:
        detail = care.specimen_definition(item["slug"])
        if (
            not detail
            or detail.get("id") != item["id"]
            or detail.get("status") != "active"
            or _coding(detail.get("type_collected"))
            != _coding(item.get("type_collected"))
        ):
            raise ValidationError(
                "A required CARE specimen definition is unavailable or changed. Refresh the catalogue."
            )
        specimens.append(
            {
                **_summary(detail),
                "type": _coding(detail.get("type_collected"))[1],
                "system": _coding(detail.get("type_collected"))[0],
            }
        )
    return panel, specimens


def _observation(
    device,
    definition,
    specimens,
    inventory,
    effective,
    override,
    received,
    component=None,
    saved="",
):
    did = str(definition["id"])
    target = component or definition
    part = component_code(component)
    source_system, code, _ = _coding(target.get("code"))
    unit = _coding(target.get("permitted_unit"))[1]
    method = _coding(definition.get("method"))[1]
    kind = target.get("permitted_data_type")
    row = {
        "id": did,
        "key": row_key(did, part),
        "component": part,
        "title": definition["title"]
        + (f" — {(target.get('code') or {}).get('display') or code}" if part else ""),
        "system": source_system,
        "code": code,
        "unit": unit,
        "unit_display": (target.get("permitted_unit") or {}).get("display", ""),
        "data_type": kind,
        "slug": definition["slug"],
        "method": method,
        "source_code": "",
        "status": "select",
        "choices": [],
    }
    types = {s["type"] for s in specimens}
    choices = row["choices"] = [
        a["code"]
        for a in inventory
        if matches(target, a["unit"]) and (not types or types == {a["specimen"]})
    ]
    if override == MANUAL:
        row.update(status="manual", source_code=MANUAL)
        return row
    if (definition.get("facility") or {}).get("id") != str(
        device.gateway.facility_id
    ) or definition.get("status") != "active":
        row.update(
            status="conflict", reason="An active facility definition is required."
        )
        return row
    if reason := unsupported(row["title"], target):
        row.update(status="conflict", reason=reason)
        return row
    if part and {"push", "query"}.intersection(device.capabilities):
        # shortcut: component definitions are results-only, add order dispatch when a query/push analyzer needs them.
        row.update(
            status="conflict",
            reason="Observations with components need a results-only machine.",
        )
        return row
    codings = clinical_codes().get(device.profile, {})
    prior = {
        m.source_code
        for m in effective.values()
        if str(m.definition_id) == did
        and m.component_code == part
        and m.method == method
        and m.source_code in choices
    }
    matched = [
        key
        for key in choices
        if codings.get(key) == {"system": source_system, "code": code}
    ]
    if saved in prior:
        prior = {saved}
    chosen = override or (next(iter(prior)) if len(prior) == 1 else "")
    status = "approved" if chosen in prior else "matched"
    if not chosen and not prior and not method and len(matched) == 1:
        chosen = matched[0]
    if (
        not override
        and chosen
        and any(
            m.source_code == chosen
            and m.method == method
            and row_key(m.definition_id, m.component_code) != row["key"]
            for m in effective.values()
        )
    ):
        row["reason"] = (
            f"{chosen} is matched to another CARE test. Choose the analyzer test for this one."
        )
        return row
    coded = {
        key
        for key, coding in codings.items()
        if coding == {"system": source_system, "code": code}
    }
    if chosen and chosen in choices:
        unit_sent = next(a["unit"] for a in inventory if a["code"] == chosen)
        row.update(
            source_code=chosen,
            status=status,
            reason=describe(row["title"], target, unit_sent),
        )
        # A variant such as CREA_2R counts as CREA.
        if coded and not coded & {chosen, chosen.partition("_")[0]}:
            row.update(
                status="check",
                reason=f"On this analyzer, {row['title']} is usually {' or '.join(sorted(coded))}. "
                f"With this choice, {chosen} values are filed in CARE as {row['title']}.",
            )
    elif not choices or override:
        # Coded like the CARE test, or a variant of one such as CREA_2R for CREA.
        related = [
            a
            for a in inventory
            if a["code"] in coded or a["code"].partition("_")[0] in coded
        ]
        sent = (
            [a for a in inventory if a["code"] == override]
            if override
            else [a for a in related if a["code"] in received] or related
        )
        row.update(
            status="conflict",
            reason=_mismatch(row["title"], unit, specimens, inventory, sent),
        )
    else:
        row["reason"] = "Choose the analyzer test that gives this result."
    return row


def _mismatch(title, unit, specimens, inventory, sent):
    """Say both sides, so the operator can tell a unit problem from a specimen one."""
    places = " or ".join(f"{s['title']} ({s['type']})" for s in specimens)
    wanted = f"CARE {title} expects {unit or 'no unit'}" + (
        f" on {places}" if places else ""
    )
    if sent:
        return (
            wanted
            + "; "
            + "; ".join(
                f"analyzer {a['code']} sends {a['unit'] or 'no unit'} on {a['specimen']}"
                for a in sent[:3]
            )
            + (
                ". Choose the analyzer specimen above"
                if any(a["unit"] == unit for a in sent)
                else ". Ask the person who manages tests in CARE about the unit"
            )
            + ", or choose Not from this machine."
        )
    types = {s["type"] for s in specimens}
    on_specimen = [a for a in inventory if not types or types == {a["specimen"]}]
    if not on_specimen:
        return (
            wanted
            + ", but the analyzer reports nothing on that specimen. Choose the analyzer specimen above."
        )
    return (
        wanted + ", and no test on this analyzer fits. Choose Not from this machine, "
        "or press Choose different tests if this CARE test was ticked by mistake."
    )


def _plan(device, data, user):
    from .clinical import scoped

    care = None
    aliases = care_specimens(device)
    aliases.update({x["specimen"]: x["care_code"] for x in data.get("specimens", [])})
    raw_specimens = sorted(
        {a["specimen"] for a in get_profile(device.profile)["assays"]}
    )
    if set(aliases) - set(raw_specimens):
        raise ValidationError("Choose a specimen this machine's profile reports.")
    inventory = [
        {
            "code": a["code"],
            "unit": a["unit"],
            "specimen": aliases.get(a["specimen"], a["specimen"]),
        }
        for a in get_profile(device.profile)["assays"]
    ]
    effective = {
        (m.direction, m.source_code, m.specimen_type, m.method): m
        for m in current_approvals(device)
    }
    overrides = {
        row_key(x["definition_id"], x["component_code"]): x["source_code"]
        for x in data.get("overrides", [])
    }
    panels, fingerprints, observed_ids = [], {}, set()
    targets: dict[str, str] = {}
    blockers = [
        f"{owner.title} is already used by {owner.device.name} on {owner.device.gateway.name}, and a CARE test can belong to only one analyzer. "
        f"To move it here, remove it from {owner.device.name} first: {owner.device.name} then stops sending it to CARE."
        for owner in owners(device.gateway, [r["id"] for r in data["activities"]])
        .exclude(device=device)
        .order_by("slug", "device__name")
    ]
    if device.gateway.revoked and data["activities"]:
        blockers.append(
            "This gateway is revoked. Clear its selections or re-enroll the gateway before assigning activities."
        )
    remote_definitions = {}
    received = {code for r in recent_results(device) for code, _, _ in r["carried"]}
    for ref in sorted(data["activities"], key=lambda r: str(r["id"])):
        if care is None:
            care = scoped(device.gateway.facility_id)
        panel, specimens = _load_panel(care, ref)
        for spec in specimens:
            spec["machine"] = [
                r for r in raw_specimens if aliases.get(r, r) == spec["type"]
            ]
            # Only a CARE code the profile does not already use needs the operator's mapping.
            spec["choosable"] = spec["type"] not in raw_specimens
        pid = panel["id"]
        fingerprints[pid] = panel_fingerprint(panel)
        saved = _binding(device, panel)
        observations = []
        for definition in panel.get("observation_result_requirements") or []:
            slug = definition["slug"]
            if slug not in remote_definitions:
                remote_definitions[slug] = care.observation_definition(slug)
            detail = remote_definitions[slug]
            if not detail or observation_signature(detail) != observation_signature(
                definition
            ):
                raise Conflict(
                    "A required CARE observation changed or is unavailable. Refresh the activity."
                )
            did = str(definition["id"])
            for component in definition.get("component") or [None]:
                key = row_key(did, component_code(component))
                # What was saved, "Not from this machine" included, stays until changed.
                kept = saved.assays.get(key, {}) if saved else {}
                row = _observation(
                    device,
                    definition,
                    specimens,
                    inventory,
                    effective,
                    overrides.get(key) or (MANUAL if kept.get("manual") else None),
                    received,
                    component,
                    kept.get("source_code", ""),
                )
                observed_ids.add(key)
                observations.append(row)
                if row["status"] in {"select", "conflict"}:
                    blockers.append(row["title"] + " — " + row["reason"])
                elif row["status"] != "manual":
                    code = row["source_code"]
                    if code in targets and targets[code] != key:
                        blockers.append(
                            f"{code} is chosen for more than one CARE test. Keep it only on the right one."
                        )
                    targets[code] = key
        if len({r["key"] for r in observations}) != len(observations):
            blockers.append(
                panel["title"] + " contains a repeated observation requirement."
            )
        if not observations:
            blockers.append(panel["title"] + " has no observation requirements.")
        elif all(r["status"] == "manual" for r in observations):
            blockers.append(panel["title"] + " has nothing from this machine.")
        panels.append(
            {**_summary(panel), "specimens": specimens, "observations": observations}
        )
    if overrides.keys() - observed_ids:
        raise ValidationError(
            "Every override must reference an observation in the selection."
        )
    revision = device.activity_revision
    evidence = [
        str(user.pk),
        device.gateway.tenant,
        device.gateway.facility_id,
        device.pk,
        device.profile,
        device.mode,
        device.capabilities,
        revision,
        panels,
        fingerprints,
        blockers,
        sorted(str(m.pk) for m in effective.values()),
        inventory,
        sorted(aliases.items()),
    ]
    preview = {
        "activities": panels,
        "blockers": blockers,
        "expected_revision": revision,
        "assays": inventory,
        "specimen_options": raw_specimens,
        "preview_token": salted_hmac(
            "activity-approval-v1", _json(evidence), algorithm="sha256"
        ).hexdigest(),
    }
    return preview, effective, fingerprints


def preview(device, data, user):
    return _plan(device, data, user)[0]


def _mapping_ids(device, user, row, assay, effective):
    ids = []
    directions = (
        ["result", "order"]
        if {"push", "query"}.intersection(device.capabilities)
        else ["result"]
    )
    for direction in directions:
        key = (direction, assay["code"], assay["specimen"], row["method"])
        prior = effective.get(key)
        if (
            not prior
            or str(prior.definition_id) != row["id"]
            or prior.component_code != row["component"]
            or prior.unit != assay["unit"]
        ):
            record = Mapping.objects.create(
                device=device,
                direction=direction,
                source_code=assay["code"],
                definition_id=row["id"],
                specimen_type=assay["specimen"],
                method=row["method"],
                unit=assay["unit"],
                component_code=row["component"],
                coding_system="urn:ohc:lab-connect:" + device.profile,
                version=prior.version + 1 if prior else 1,
                approved_by=user,
            )
            effective[key] = record
            audit(
                device.gateway,
                "mapping_approved",
                record.pk,
                device=device,
                actor=user,
                version=record.version,
            )
            prior = record
        ids.append(str(prior.pk))
    return ids


def expectations(bindings):
    """What CARE expects for each (analyzer test, unit, specimen) the saved tests read."""
    found: dict[tuple, list] = {}
    for b in bindings:
        for v in b.assays.values():
            if not v.get("manual"):
                found.setdefault(
                    (v["source_code"], v["unit"], v["specimen"]), []
                ).append(
                    {"activity": b.title, "activity_slug": b.slug, **v.get("care", {})}
                )
    return found


def unusual_matches(device):
    """Why each saved match that is not the usual one for its CARE test needs a look."""
    return sorted(
        {
            a["care"]["check"]
            for b in current_bindings(device)
            for a in b.assays.values()
            if a.get("care", {}).get("check")
        }
    )


def required_by(groups):
    """Each (analyzer test, unit, specimen) the saved CARE tests read from the machine."""
    return {
        (v["source_code"], v["unit"], v["specimen"])
        for group in groups
        for v in group.values()
        if not v.get("manual")
    }


def tested_in(commissioning):
    return {
        (a["code"], a["unit"], a.get("specimen", commissioning.get("specimen_type")))
        for a in commissioning.get("analytes", [])
    }


def covered_by_test(commissioning, groups):
    required = required_by(groups)
    return bool(required) and required <= tested_in(commissioning)


def approve(device, data, user):
    confirmation = _hash([user.pk, data])
    if device.activity_last_request == confirmation:
        return {
            "activity_revision": device.activity_revision,
            "activities": bound_summary(device),
        }
    if data["expected_revision"] != device.activity_revision:
        raise Conflict("Activity selection changed. Review a fresh preview.")
    result, effective, fingerprints = _plan(device, data, user)
    if result["preview_token"] != data["preview_token"]:
        raise Conflict(
            "The catalogue or machine approvals changed. Review a fresh preview."
        )
    if result["blockers"]:
        raise ValidationError({"activities": result["blockers"]})
    revision = device.activity_revision + 1
    previous = {str(b.activity_id): b for b in current_bindings(device)}
    changed = False
    inventory = {a["code"]: a for a in result["assays"]}
    for panel in result["activities"]:
        pid = panel["id"]
        assays = {}
        for row in panel["observations"]:
            if row["status"] == "manual":
                assays[row["key"]] = {"manual": True}
                continue
            assay = inventory[row["source_code"]]
            assays[row["key"]] = {
                "source_code": assay["code"],
                "unit": assay["unit"],
                "method": row["method"],
                "specimen": assay["specimen"],
                "mapping_ids": _mapping_ids(device, user, row, assay, effective),
                # Shown in Settings next to the analyzer test; no CARE call needed later.
                "care": {
                    **{
                        k: row[k]
                        for k in ("title", "slug", "unit", "unit_display", "data_type")
                    },
                    "specimens": [
                        {k: s[k] for k in ("title", "slug", "type")}
                        for s in panel["specimens"]
                    ],
                    **({"check": row["reason"]} if row["status"] == "check" else {}),
                },
                **({"component": row["component"]} if row["component"] else {}),
            }
        old = previous.pop(pid, None)
        if old and old.fingerprint == fingerprints[pid] and old.assays == assays:
            continue
        changed = True
        if old:
            old.retired_at = timezone.now()
            old.save(update_fields=["retired_at"])
        ActivityBinding.objects.create(
            device=device,
            activity_id=pid,
            slug=panel["slug"],
            title=panel["title"],
            fingerprint=fingerprints[pid],
            assays=assays,
            revision=revision,
            approved_by=user,
        )
    Issue.objects.filter(device=device, code="activity_changed", open=True).update(
        open=False, resolution="The analyzer's tests were saved again."
    )
    if not changed and not previous and device.activity_revision:
        return {
            "activity_revision": device.activity_revision,
            "activities": bound_summary(device),
        }
    for choice in data.get("specimens", []):
        SpecimenAlias.objects.update_or_create(
            tenant=device.gateway.tenant,
            facility_id=device.gateway.facility_id,
            profile=device.profile,
            specimen=choice["specimen"],
            defaults={"care_code": choice["care_code"], "changed_by": user},
        )
    ActivityBinding.objects.filter(pk__in=[b.pk for b in previous.values()]).update(
        retired_at=timezone.now()
    )
    if (
        result["activities"]
        and device.status != "draft"
        and not covered_by_test(
            device.commissioning, (b.assays for b in current_bindings(device))
        )
    ):
        device.status = "draft"
    device.activity_revision = revision
    device.activity_last_request = confirmation
    device.save(update_fields=["activity_revision", "activity_last_request", "status"])
    audit(
        device.gateway,
        "activities_approved",
        device.pk,
        device=device,
        actor=user,
        revision=revision,
        activities=[p["id"] for p in result["activities"]],
    )
    return {"activity_revision": revision, "activities": bound_summary(device)}
