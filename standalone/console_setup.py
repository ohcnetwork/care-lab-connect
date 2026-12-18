"""Server-rendered operator forms for instrument configuration and qualification."""

import hashlib
from datetime import timedelta
from typing import Any, Never

from django.core import signing
from django.utils import timezone

from labconnect.protocol import get_profile

from .activity_config import MANUAL, row_key
from .console import ConsoleError
from .models import Mapping
from .operators import operator_identifier, tenant
from .templatetags.console_display import timestamp

PROFILE_IDS = (
    "cbc-hl7-v1",
    "chem-astm-v1",
    "adx-heme-340-v1",
    "adx-autochem-200-v1",
)
MODES = {
    "query": "Analyzer looks up orders by barcode",
    "push": "Orders sent automatically",
    "results": "Results only",
}
STATES = {
    "active": "Live",
    "paused": "On hold",
    "commissioning": "Needs test sample",
    "needs_activity": "Needs tests checked",
    "revoked": "Lab PC disconnected",
    "legacy": "Older setup",
}
# Plain names for each direction on the sign-off form.
DIRECTIONS = {
    "results": "Results",
    "query": "Barcode order lookups",
    "push": "Orders sent automatically",
}
STEPS = (
    "Connect the lab PC",
    "Choose the analyzer",
    "Check test names and units",
    "Send a test sample",
    "Go live",
)
MACHINE_ACTIONS = {
    "find-activities",
    "review-requirements",
    "review-release",
    "review-changes",
    "save-setup",
    "edit-selection",
}
SIGNOFF_LIMIT = 10 * 1024 * 1024
MAPPING_STATES = {
    "approved": "Matched before",
    "matched": "Matched",
    "select": "Choose analyzer test",
    "conflict": "Needs attention",
    "manual": "Entered in CARE",
}


def _require(dashboard, permission):
    if not dashboard["permissions"][permission]:
        raise ConsoleError(403, "Your operator account does not have this permission.")


def _find(rows, identity, message):
    for row in rows:
        if str(row["id"]) == str(identity):
            return row
    _fail(message)


def _fail(message) -> Never:
    raise ConsoleError(400, message)


def _stamp(value, purpose):
    return signing.dumps(value, salt="labconnect.console." + purpose, compress=True)


def _unstamp(value, purpose):
    try:
        return signing.loads(value, salt="labconnect.console." + purpose)
    except signing.BadSignature:
        raise ConsoleError(
            400, "This form is invalid. Reopen the page and review again."
        ) from None


def _profile(identity):
    if identity not in PROFILE_IDS:
        _fail("Choose a supported instrument profile.")
    return get_profile(identity)


def _machine_page(dashboard, api, machine, query="", selected=None, catalog=True):
    context = {"machine": machine, "activity_query": query}
    if not machine:
        return context
    state = machine["automation"]["state"]
    context.update(
        state_name=STATES[state],
        workflow=MODES[machine["mode"]],
        revoked=state == "revoked",
    )
    if not dashboard["permissions"]["approve"] or state == "revoked" or not catalog:
        return context
    if selected is None:
        selected = machine["activities"]
    chosen = {str(a["id"]): a for a in selected}
    rows = dict(chosen)
    rows.update(
        {
            str(a["id"]): a
            for a in api("lc-activities", query={"title": query})["results"]
        }
    )
    context["options"] = [
        {
            **a,
            "value": _stamp(
                {key: a[key] for key in ("id", "slug", "title")}, "activity"
            ),
            "selected": identity in chosen,
        }
        for identity, a in rows.items()
    ]
    return context


def _selection(post):
    options = post.getlist("activity")
    if len(options) > 50:
        _fail("Choose up to 50 CARE tests.")
    return [_unstamp(option, "activity") for option in options]


def _choices(post):
    choices = {}
    for name in post:
        prefix, _, key = name.partition("_")
        if prefix in {"assay", "specimen"} and key:
            values = set(post.getlist(name))
            if len(values) != 1:
                _fail(
                    "Use the same choice wherever several CARE tests share a result or specimen."
                )
            choices[key if prefix == "assay" else "specimen|" + key] = values.pop()
    return choices


def _review(
    request, dashboard, api, machine, selected, overrides, query, specimens=None
):
    specimens = specimens or {}
    payload = {
        "activities": [{"id": a["id"], "slug": a["slug"]} for a in selected],
        "overrides": [
            {
                "definition_id": key.partition("|")[0],
                "component_code": key.partition("|")[2],
                "source_code": value,
            }
            for key, value in overrides.items()
            if value
        ],
        "specimens": [
            {"care_code": care, "specimen": value}
            for care, value in specimens.items()
            if value
        ],
    }
    plan = api("lc-activity-preview", method="POST", data=payload, pk=machine["id"])
    # With one machine specimen there is nothing to choose: use it and preview again.
    only = plan["specimen_options"]
    unset = {
        spec["type"]
        for panel in plan["activities"]
        for spec in panel["specimens"]
        if spec["choosable"] and not spec["machine"] and spec["type"] not in specimens
    }
    if len(only) == 1 and unset:
        specimens = {**specimens, **dict.fromkeys(unset, only[0])}
        payload["specimens"] += [
            {"care_code": care, "specimen": only[0]} for care in sorted(unset)
        ]
        plan = api("lc-activity-preview", method="POST", data=payload, pk=machine["id"])
    choices = {}
    shown = {}
    for panel in plan["activities"]:
        for spec in panel["specimens"]:
            if spec["choosable"]:
                current = specimens.get(spec["type"]) or next(iter(spec["machine"]), "")
                spec["chosen"] = current
                choices["specimen|" + spec["type"]] = current
        for row in panel["observations"]:
            row["status_name"] = MAPPING_STATES[row["status"]]
            if row.get("reason"):
                shown[row["title"] + " — " + row["reason"]] = row["title"]
            # Every row can be marked as not sent by this machine.
            choices[row["key"]] = row["source_code"] or ""
    # The row already shows its reason; the summary only names it.
    plan["blockers"] = [shown.get(b, b) for b in plan["blockers"]]
    review = {
        "user": str(request.user.pk),
        "machine": str(machine["id"]),
        "selected": selected,
        "payload": payload,
        "choices": choices,
        "token": plan["preview_token"],
        "revision": plan["expected_revision"],
        "query": query,
        # Anything the approver should look at before saving: blockers or row notes.
        "blocked": bool(plan["blockers"]),
        "flagged": bool(plan["blockers"])
        or any(
            row.get("reason")
            for panel in plan["activities"]
            for row in panel["observations"]
        ),
    }
    context = _machine_page(dashboard, api, machine, query, selected, catalog=False)
    context.update(
        plan=plan,
        manual=MANUAL,
        selection=selected,
        review_state=_stamp(review, "machine-review"),
    )
    return context


def _machine_action(request, dashboard, api):
    _require(dashboard, "approve")
    post = request.POST
    machine = _find(
        dashboard["devices"], post.get("machine"), "Choose a machine at this facility."
    )
    op = post.get("action")
    revoked = machine["automation"]["state"] == "revoked"
    revision = machine["activity_revision"] or 0
    if op in {"find-activities", "review-requirements", "review-release"}:
        if str(revision) != post.get("revision"):
            raise ConsoleError(
                409,
                "This analyzer changed. Reopen its test names and units and review them again.",
            )
        if revoked != (op == "review-release"):
            _fail(
                "This analyzer’s lab PC was revoked, so its saved tests can only be released."
            )
        selected = [] if revoked else _selection(post)
        query = post.get("title", "")[:160]
        if op == "find-activities":
            return _machine_page(dashboard, api, machine, query, selected)
        if (
            not selected
            and not machine["activities"]
            and machine["automation"]["state"] != "legacy"
        ):
            _fail("Choose at least one CARE test for this analyzer.")
        return _review(request, dashboard, api, machine, selected, {}, query)
    if op not in {"review-changes", "save-setup", "edit-selection"}:
        _fail("Choose a machine setup action.")
    state = _unstamp(post.get("review_state", ""), "machine-review")
    if state["user"] != str(request.user.pk) or state["machine"] != str(machine["id"]):
        _fail("Review the selected machine with the current operator account.")
    choices = _choices(post)
    # The API recognizes an exact approval replay after a successful write.
    # A fresh review may only be constructed from the currently displayed revision.
    unchanged_save = op == "save-setup" and choices == state["choices"]
    if not unchanged_save and revision != state["revision"]:
        raise ConsoleError(
            409,
            "The machine configuration changed. Load the latest setup before continuing.",
        )
    if revoked and state["selected"]:
        _fail("This analyzer’s lab PC was revoked. Review releasing its saved tests.")
    if op == "edit-selection":
        return _machine_page(dashboard, api, machine, state["query"], state["selected"])
    if set(choices) != set(state["choices"]):
        _fail("Reload the complete mapping review.")
    # A save on a blocked review re-checks it rather than failing at the API.
    if (
        op == "review-changes"
        or choices != state["choices"]
        or (op == "save-setup" and state.get("blocked"))
    ):
        overrides = {
            row_key(o["definition_id"], o.get("component_code", "")): o["source_code"]
            for o in state["payload"]["overrides"]
        }
        specimens = {
            o["care_code"]: o["specimen"] for o in state["payload"].get("specimens", [])
        }
        for key, value in choices.items():
            if value == state["choices"][key]:
                continue
            if key.startswith("specimen|"):
                specimens[key.removeprefix("specimen|")] = value
            else:
                overrides[key] = value
        context = _review(
            request,
            dashboard,
            api,
            machine,
            state["selected"],
            overrides,
            state["query"],
            specimens,
        )
        if op == "save-setup":
            fresh = _unstamp(context["review_state"], "machine-review")
            # A change that checks out clean saves in the same click.
            if fresh["selected"] and not fresh["flagged"]:
                return _approve(api, machine, fresh)
            context["setup_notice"] = (
                "Your changes were checked. Look over the notes below, then save again."
            )
        return context
    if not state["selected"] and post.get("confirm_release") != "yes":
        _fail("Confirm removing all tests before saving.")
    return _approve(api, machine, state)


def _approve(api, machine, state):
    api(
        "lc-activity-approve",
        method="POST",
        pk=machine["id"],
        data={
            **state["payload"],
            "expected_revision": state["revision"],
            "preview_token": state["token"],
        },
    )
    message = (
        "Test names and units saved."
        if state["selected"]
        else "Test names and units saved. Automatic routing is on hold."
    )
    return api.redirect(message, machine=machine["id"])


def _online(gateway):
    """Heard from in the last two minutes; the gateway checks in every few seconds."""
    seen = timestamp(gateway["last_seen"])
    return bool(seen) and timezone.now() - seen < timedelta(minutes=2)


def _step(machine):
    """The first unfinished setup step for a bound analyzer."""
    if machine["activity_revision"] is not None and not machine["activities"]:
        return 3
    if machine["status"] == "draft":
        return 5 if (machine["commissioning"] or {}).get("connection_ok") else 4
    return 5


def _overview(dashboard, api):
    models = {i: _profile(i)["model"] for i in PROFILE_IDS}
    return {
        "analyzers": [
            {
                **d,
                "model": models.get(d["profile"], d["profile"]),
                "state_name": STATES[d["automation"]["state"]],
                "live": d["status"] != "draft",
                "next": STEPS[_step(d) - 1],
                "url": api.url(machine=d["id"]),
            }
            for d in dashboard["devices"]
        ],
        "add_url": api.url(add=1),
    }


def _facility_page(dashboard, api, params, catalog=True, step=None):
    identity = params.get("machine", "")
    if not identity and not params.get("add"):
        return _overview(dashboard, api)
    machine = (
        _find(dashboard["devices"], identity, "Choose a machine at this facility.")
        if identity
        else None
    )
    gateways = [
        {**g, "online": _online(g)} for g in dashboard["gateways"] if not g["revoked"]
    ]
    current = _step(machine) if machine else (2 if gateways else 1)
    if step is None:
        asked = params.get("step", "")
        step = int(asked) if asked in {"1", "2", "3", "4", "5"} else current
    if not machine:
        step = min(step, current)
    where = {"machine": machine["id"]} if machine else {"add": 1}
    done = [bool(gateways), bool(machine), False, False, False]
    if machine:
        tested = (machine["commissioning"] or {}).get("connection_ok")
        live = machine["status"] != "draft"
        done[2:] = [
            machine["activity_revision"] is None or bool(machine["activities"]),
            bool(tested) or live,
            live,
        ]
    context = {
        "step": step,
        "step_name": STEPS[step - 1],
        "steps": [
            {
                "n": n,
                "label": label,
                "done": done[n - 1],
                "url": api.url(**where, step=n) if machine or n <= current else "",
            }
            for n, label in enumerate(STEPS, 1)
        ],
        "machine": machine,
        "available_gateways": gateways,
        "next_url": api.url(**where, step=step + 1) if step < len(STEPS) else "",
    }
    try:
        if step == 1 and gateways and dashboard["permissions"]["manage"]:
            context["order_locations"] = api("lc-locations")
        elif step in {3, 5} and machine:
            context["location_warnings"] = api(
                "lc-locations", query={"machine": machine["id"]}
            )["warnings"]
    except ConsoleError:
        context["order_locations_unavailable"] = step == 1
    if not machine:
        profile = _profile(params.get("profile") or PROFILE_IDS[0])
        caps = profile["capabilities"]
        context.update(
            profile=profile,
            profiles=[_profile(i) for i in PROFILE_IDS],
            modes=[
                (key, label, caps[key]["evidence"] == "draft")
                for key, label in MODES.items()
                if caps[key]["supported"]
            ],
            # A draft workflow can never go live, so start on one that can.
            default_mode=next(
                (
                    k
                    for k in MODES
                    if caps[k]["supported"] and caps[k]["evidence"] != "draft"
                ),
                "",
            ),
        )
        return context
    model = _profile(machine["profile"])
    query = params.get("title", "")[:160]
    context.update(
        _machine_page(dashboard, api, machine, query, catalog=catalog and step == 3)
    )
    context.update(
        gateway_name=next(
            (
                g["name"]
                for g in dashboard["gateways"]
                if str(g["id"]) == str(machine["gateway_id"])
            ),
            "",
        ),
        test_receipts=[
            r
            for r in dashboard["receipts"]
            if str(r["device_id"]) == str(machine["id"])
            and r["status"] == "commissioning"
        ],
        machine_profile=model,
        unverified=[
            c
            for c in machine["capabilities"]
            if model["capabilities"][c]["evidence"] != "bench-verified"
        ],
        direction_fields=_directions(machine, model),
        host_mode=MODES[machine["mode"]],
        today=timezone.localdate().isoformat(),
    )
    return context


def _settings_page(dashboard, connect=False):
    models = {i: _profile(i)["model"] for i in PROFILE_IDS}
    holds: dict[str, dict[str, Any]] = {}
    for d in dashboard["devices"]:
        hold = holds.setdefault(
            d["profile"],
            {
                "id": d["profile"],
                "model": models.get(d["profile"], d["profile"]),
                "names": [],
                "paused": False,
            },
        )
        hold["names"].append(d["name"])
        hold["paused"] |= bool(d["profile_paused"])
    return {
        "connect": connect,
        "holds": list(holds.values()),
        "online": [str(g["id"]) for g in dashboard["gateways"] if _online(g)],
    }


def _directions(machine, model):
    measured = machine["telemetry"].get("max_response_ms")
    trace = (machine["commissioning"] or {}).get("trace_sha256", "")
    return [
        {
            "name": c,
            "role": "serial-sender"
            if model["transport"] == "serial-astm"
            else ("tcp-server" if c == "push" else "tcp-client"),
            # The gateway times its own replies; push acceptance is the analyzer's and is entered.
            "max_ms": measured if c != "push" else None,
            "trace": trace,
            "label": DIRECTIONS.get(c, c.capitalize()),
        }
        for c in machine["capabilities"]
    ]


def _facility_action(request, dashboard, api):
    post = request.POST
    op = post.get("action")
    _require(
        dashboard,
        {"inspect-receipt": "review", "test-copy": "review", "activate": "approve"}.get(
            op, "manage"
        ),
    )
    if op == "enroll":
        issue = api("lc-enroll", method="POST", data={"name": post.get("name", "")})
        return {"issued": issue}
    if op in {"rotate", "revoke", "confirm-rotate", "confirm-revoke"}:
        gateway = _find(
            dashboard["gateways"],
            post.get("gateway"),
            "Select a gateway at this facility.",
        )
        if op in {"rotate", "revoke"}:
            return {
                "confirm_gateway": gateway,
                "gateway_operation": op,
            }
        action_name = op.removeprefix("confirm-")
        result = api("lc-" + action_name, method="POST", pk=gateway["id"], data={})
        if action_name == "rotate":
            return {"issued": result}
        return api.redirect("Lab PC disconnected.")
    if op == "order-locations":
        api(
            "lc-order-locations",
            method="POST",
            data={
                "locations": post.getlist("location"),
                "encounters": [
                    x.strip()
                    for x in post.get("encounters", "").split(",")
                    if x.strip()
                ],
            },
        )
        where = {"machine": post["machine"]} if post.get("machine") else {"add": 1}
        return api.redirect("Order locations saved.", **where, step=1)
    if op == "bind":
        profile = _profile(post.get("profile"))
        mode = post.get("mode", "")
        connection = (
            {"transport": "astm-serial", "port": post.get("port", ""), "baud": 9600}
            if profile["transport"] == "serial-astm"
            else {
                "transport": "mllp",
                "listen": post.get("listen", ""),
                "peer_ip": post.get("peer_ip", ""),
            }
        )
        if mode == "push":
            connection["push_address"] = post.get("push_address", "")
        device = api(
            "lc-devices",
            method="POST",
            data={
                "gateway_id": post.get("gateway"),
                "name": post.get("name", ""),
                "profile": profile["id"],
                "mode": mode,
                "capabilities": ["results"] if mode == "results" else ["results", mode],
                "connection": connection,
            },
        )
        return api.redirect(
            "Analyzer added. Next, check its test names and units.",
            machine=device["id"],
        )
    if op == "profile-hold":
        profile = _profile(post.get("profile"))
        value = _hold(post)
        api(
            "lc-profile-pause",
            method="POST",
            profile=profile["id"],
            data={"paused": value},
        )
        return api.redirect(
            "Model paused at this facility."
            if value
            else "Model resumed. Analyzers paused one by one stay paused."
        )
    machine = _find(
        dashboard["devices"], post.get("machine"), "Select a machine at this facility."
    )
    if op == "machine-hold":
        value = _hold(post)
        api("lc-pause", method="POST", pk=machine["id"], data={"paused": value})
        return api.redirect(
            "Analyzer paused." if value else "Analyzer resumed.",
            machine=machine["id"],
        )
    if op == "edit-connection":
        connection = {
            key: post[key].strip() for key in ("listen", "peer_ip") if key in post
        }
        api(
            "lc-connection",
            method="POST",
            pk=machine["id"],
            data={"connection": connection},
        )
        back = post.get("step", "")
        return api.redirect(
            "Connection saved. The lab PC picks it up within a minute.",
            machine=machine["id"],
            **({"step": back} if back in {"2", "4"} else {}),
        )
    if op == "inspect-receipt":
        api(
            "lc-commission",
            method="POST",
            pk=machine["id"],
            data={
                "barcode": post.get("barcode", ""),
                "receipt_id": post.get("receipt_id"),
                "connection_ok": post.get("connection_ok") == "yes",
            },
        )
        # Stay on the sample step so the results can be compared with the printout.
        return api.redirect(
            "Test sample checked. Compare the results below with the analyzer printout.",
            machine=machine["id"],
            step=4,
        )
    if op == "test-copy":
        receipt = _find(
            [
                r
                for r in dashboard["receipts"]
                if str(r["device_id"]) == str(machine["id"])
            ],
            post.get("receipt_id"),
            "Choose a result from this analyzer.",
        )
        sample_id = post.get("sample_id", "").strip()
        api(
            "lc-test-copy",
            method="POST",
            pk=receipt["id"],
            data={"sample_id": sample_id},
        )
        return api.redirect(
            f"Test copy sent to CARE sample {sample_id}. It shows in CARE within a minute.",
            machine=machine["id"],
            step=4,
        )
    if op == "activate":
        level = post.get("level")
        payload = {"level": level}
        if level == "bench_verified":
            profile = _profile(machine["profile"])
            signoff = request.FILES.get("signoff")
            if not signoff or signoff.size > SIGNOFF_LIMIT:
                _fail("Attach the signed sign-off sheet (up to 10 MB).")
            if post.get("attest") != "yes":
                _fail("Confirm that you signed off this analyzer.")
            digest = hashlib.sha256()
            for chunk in signoff.chunks():
                digest.update(chunk)
            evidence = {
                "host_mode": MODES[machine["mode"]],
                "date": timezone.localdate().isoformat(),
                "record": "urn:sha256:" + digest.hexdigest(),
                "sha256": digest.hexdigest(),
                "model": profile["model"],
                "firmware": profile["firmware"],
                "approver": str(operator_identifier(request.user)),
                "directions": {
                    d["name"]: {
                        "role": d["role"],
                        "max_ms": d["max_ms"] or post.get("max_ms_" + d["name"]),
                        "trace_sha256": d["trace"]
                        or post.get("trace_" + d["name"], ""),
                    }
                    for d in _directions(machine, profile)
                },
            }
            payload["evidence"] = evidence
        api("lc-activate", method="POST", pk=machine["id"], data=payload)
        # Step 5 itself says the analyzer is live; no banner on top of it.
        return api.redirect(machine=machine["id"])
    _fail("Choose a facility setup action.")


def _hold(post):
    if post.get("paused") not in {"yes", "no"}:
        _fail("Choose whether to pause or resume operation.")
    return post["paused"] == "yes"


def _mapping_page(dashboard, api, identity="", query=""):
    devices = [
        d
        for d in dashboard["devices"]
        if d["activity_revision"] is None and d["automation"]["state"] != "revoked"
    ]
    machine = (
        _find(devices, identity, "Choose a legacy instrument with individual mappings.")
        if identity
        else next(iter(devices), None)
    )
    context = {"manual_devices": devices, "machine": machine, "definition_query": query}
    definitions = []
    if machine and dashboard["permissions"]["approve"]:
        definitions = api("lc-definitions", query={"title": query})["results"]
        context.update(
            assays=_profile(machine["profile"])["assays"],
            outgoing=bool({"push", "query"}.intersection(machine["capabilities"])),
            definitions=definitions,
        )
    if (
        dashboard["mappings"]
        and not definitions
        and dashboard["permissions"]["approve"]
    ):
        # The history table names CARE tests even when no older-style analyzer is open.
        definitions = api("lc-definitions", query={"title": ""})["results"]
    titles = {str(d["id"]): d["title"] for d in definitions}
    devices_by_id = {str(d["id"]): d["name"] for d in dashboard["devices"]}
    context["history"] = [
        {
            **row,
            "machine_name": devices_by_id.get(str(row["device_id"])),
            "definition_name": titles.get(
                str(row["definition_id"]), "CARE test not found"
            ),
        }
        for row in dashboard["mappings"]
    ]
    return context


def _mapping_action(request, dashboard, api):
    _require(dashboard, "approve")
    post = request.POST
    machine = _find(
        dashboard["devices"], post.get("machine"), "Choose a legacy instrument."
    )
    if (
        machine["activity_revision"] is not None
        or machine["automation"]["state"] == "revoked"
    ):
        _fail("Update this analyzer’s test names and units in Facility setup.")
    if post.get("action") == "save-mapping":
        stamp = _unstamp(post.get("mapping_review", ""), "mapping")
        if stamp["user"] != str(request.user.pk) or stamp["data"]["device_id"] != str(
            machine["id"]
        ):
            _fail("Review this instrument’s mapping before approval.")
        api("lc-mappings", method="POST", data=stamp["data"])
        return api.redirect("Mapping revision approved.", machine=machine["id"])
    if post.get("action") != "review-mapping":
        _fail("Choose a mapping approval action.")
    context = _mapping_page(dashboard, api, machine["id"], post.get("title", "")[:160])
    definition = _find(
        context["definitions"],
        post.get("definition_id"),
        "Choose an active definition returned for this facility.",
    )
    assay = next(
        (a for a in context["assays"] if a["code"] == post.get("source_code")), None
    )
    direction = post.get("direction")
    if not assay or direction not in (
        ["result", "order"] if context["outgoing"] else ["result"]
    ):
        _fail("Choose a supported assay and direction.")
    method = (definition.get("method") or {}).get("code", "")
    payload = {
        "device_id": str(machine["id"]),
        "definition_id": definition["id"],
        "source_code": assay["code"],
        "specimen_type": assay["specimen"],
        "unit": assay["unit"],
        "method": method,
        "direction": direction,
        "coding_system": "urn:ohc:lab-connect:" + machine["profile"],
    }
    # The history table is paginated. Approval must use the current revision of
    # this exact source key, including zero for a genuinely new mapping.
    payload["expected_version"] = (
        Mapping.objects.filter(
            device_id=machine["id"],
            device__gateway__facility_id=api.facility_id,
            device__gateway__tenant=tenant(),
            direction=direction,
            source_code=assay["code"],
            specimen_type=assay["specimen"],
            method=method,
        )
        .order_by("-version")
        .values_list("version", flat=True)
        .first()
        or 0
    )
    context.update(
        mapping=payload,
        target=definition,
        mapping_review=_stamp(
            {"user": str(request.user.pk), "data": payload}, "mapping"
        ),
    )
    return context


def page_context(request, tab, dashboard, api, catalog=True, step=None):
    if tab == "facility-setup":
        params = request.GET.copy()
        if request.method == "POST" and request.POST.get("machine"):
            params["machine"] = request.POST["machine"]
        context = _facility_page(dashboard, api, params, catalog, step)
        # Waiting for the analyzer's first result: look again without a click.
        if (
            context.get("step") == 4
            and request.method == "GET"
            and not context["test_receipts"]
        ):
            context["auto_refresh"] = True
        return context
    if tab == "settings":
        return _settings_page(dashboard, bool(request.GET.get("connect")))
    return _mapping_page(
        dashboard,
        api,
        request.GET.get("machine", ""),
        request.GET.get("title", "")[:160],
    )


def action(request, tab, dashboard, api):
    if tab == "mapping-approvals":
        return _mapping_action(request, dashboard, api)
    step = None
    if tab == "facility-setup" and request.POST.get("action") in MACHINE_ACTIONS:
        result = _machine_action(request, dashboard, api)
        step = 3
    else:
        result = _facility_action(request, dashboard, api)
    if not isinstance(result, dict):
        return result
    # Re-render the page the form came from, with the action's result on top.
    context = page_context(request, tab, dashboard, api, catalog=False, step=step)
    context.update(result)
    return context
