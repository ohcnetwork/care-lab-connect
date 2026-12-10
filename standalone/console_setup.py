"""Server-rendered operator forms for instrument configuration and qualification."""

from typing import Any, Never

from django.core import signing

from labconnect.protocol import get_profile

from .activity_config import row_key
from .console import ConsoleError
from .models import Mapping
from .operators import operator_identifier, tenant

PROFILE_IDS = ("cbc-hl7-v1", "chem-astm-v1")
MODES = {
    "query": "Barcode query",
    "push": "Automatic order delivery",
    "results": "Results only",
}
STATES = {
    "active": "Automatic",
    "paused": "On hold",
    "commissioning": "Commissioning required",
    "needs_activity": "Setup required",
    "revoked": "Gateway revoked",
    "legacy": "Legacy configuration",
}
MAPPING_STATES = {
    "approved": "Previously approved",
    "matched": "Profile match",
    "select": "Select an assay",
    "conflict": "Conflicting mapping",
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


def _machine(dashboard, identity, default_first=False):
    devices = dashboard["devices"]
    if identity:
        return _find(devices, identity, "Choose a machine at this facility.")
    return devices[0] if devices and (default_first or len(devices) == 1) else None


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
        _fail("Choose up to 50 CARE activities.")
    return [_unstamp(option, "activity") for option in options]


def _choices(post):
    choices = {}
    for name in post:
        if name.startswith("assay_"):
            values = set(post.getlist(name))
            if len(values) != 1:
                _fail(
                    "Use the same assay for an observation shared by several activities."
                )
            choices[name[6:]] = values.pop()
    return choices


def _review(request, dashboard, api, machine, selected, overrides, query):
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
    }
    plan = api("lc-activity-preview", method="POST", data=payload, pk=machine["id"])
    choices = {}
    for panel in plan["activities"]:
        for row in panel["observations"]:
            row["status_name"] = MAPPING_STATES[row["status"]]
            if row["choices"]:
                choices[row["key"]] = row["source_code"] or ""
    review = {
        "user": str(request.user.pk),
        "machine": str(machine["id"]),
        "selected": selected,
        "payload": payload,
        "choices": choices,
        "token": plan["preview_token"],
        "revision": plan["expected_revision"],
        "query": query,
    }
    context = _machine_page(dashboard, api, machine, query, selected, catalog=False)
    context.update(
        plan=plan, selection=selected, review_state=_stamp(review, "machine-review")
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
                "This machine changed. Reopen Machine setup and review its current activities.",
            )
        if revoked != (op == "review-release"):
            _fail("A revoked machine can only release its saved activities.")
        selected = [] if revoked else _selection(post)
        query = post.get("title", "")[:160]
        if op == "find-activities":
            return _machine_page(dashboard, api, machine, query, selected)
        if (
            not selected
            and not machine["activities"]
            and machine["automation"]["state"] != "legacy"
        ):
            _fail("Choose at least one activity for this machine.")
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
        _fail("This gateway is revoked. Review release of its saved activities.")
    if op == "edit-selection":
        return _machine_page(dashboard, api, machine, state["query"], state["selected"])
    if set(choices) != set(state["choices"]):
        _fail("Reload the complete mapping review.")
    if op == "review-changes" or choices != state["choices"]:
        overrides = {
            row_key(o["definition_id"], o.get("component_code", "")): o["source_code"]
            for o in state["payload"]["overrides"]
        }
        overrides.update(
            {
                key: value
                for key, value in choices.items()
                if value != state["choices"][key]
            }
        )
        context = _review(
            request,
            dashboard,
            api,
            machine,
            state["selected"],
            overrides,
            state["query"],
        )
        if op == "save-setup":
            context["setup_notice"] = (
                "The assay choices changed. Review the updated mappings before saving."
            )
        return context
    if not state["selected"] and post.get("confirm_release") != "yes":
        _fail("Confirm removal of all activities before saving.")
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
        "Machine setup saved."
        if state["selected"]
        else "Machine setup saved. Automatic routing is on hold."
    )
    return api.redirect(message, machine=machine["id"])


def _facility_page(dashboard, identity="", profile_id=""):
    profile = _profile(profile_id or PROFILE_IDS[0])
    machine = _machine(dashboard, identity, default_first=True)
    holds: dict[str, dict[str, Any]] = {}
    for d in dashboard["devices"]:
        hold = holds.setdefault(
            d["profile"], {"id": d["profile"], "names": [], "paused": False}
        )
        hold["names"].append(d["name"])
        hold["paused"] |= bool(d["profile_paused"])
    context = {
        "machine": machine,
        "profile": profile,
        "profiles": [_profile(i) for i in PROFILE_IDS],
        "modes": [
            (key, label)
            for key, label in MODES.items()
            if profile["capabilities"][key]["supported"]
        ],
        "available_gateways": [g for g in dashboard["gateways"] if not g["revoked"]],
        "holds": list(holds.values()),
    }
    if machine:
        model = _profile(machine["profile"])
        context.update(
            test_receipts=[
                r
                for r in dashboard["receipts"]
                if str(r["device_id"]) == str(machine["id"])
                and r["status"] == "commissioning"
            ],
            machine_profile=model,
            qualified=bool(machine["capabilities"])
            and all(
                model["capabilities"][c]["evidence"] == "bench-verified"
                for c in machine["capabilities"]
            ),
            direction_fields=[
                {
                    "name": c,
                    "role": "serial-sender"
                    if model["transport"] == "serial-astm"
                    else ("tcp-server" if c == "push" else "tcp-client"),
                }
                for c in machine["capabilities"]
            ],
        )
    return context


def _facility_action(request, dashboard, api):
    post = request.POST
    op = post.get("action")
    _require(
        dashboard,
        {"inspect-receipt": "review", "activate": "approve"}.get(op, "manage"),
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
        return api.redirect("Gateway access revoked.")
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
            "Instrument bound in draft.", machine=device["id"], profile=profile["id"]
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
            "Profile paused at this facility."
            if value
            else "Profile hold lifted. Individual instrument holds still apply."
        )
    machine = _find(
        dashboard["devices"], post.get("machine"), "Select a machine at this facility."
    )
    if op == "machine-hold":
        value = _hold(post)
        api("lc-pause", method="POST", pk=machine["id"], data={"paused": value})
        return api.redirect(
            "Instrument paused." if value else "Individual instrument hold lifted.",
            machine=machine["id"],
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
        return api.redirect("Commissioning receipt inspected.", machine=machine["id"])
    if op == "activate":
        level = post.get("level")
        payload = {"level": level}
        if level == "bench_verified":
            profile = _profile(machine["profile"])
            evidence = {
                key: post.get(key, "")
                for key in ["host_mode", "record", "date", "sha256"]
            }
            evidence.update(
                model=profile["model"],
                firmware=profile["firmware"],
                approver=str(operator_identifier(request.user)),
                directions={
                    c: {
                        "role": post.get("role_" + c, ""),
                        "max_ms": post.get("max_ms_" + c),
                        "trace_sha256": post.get("trace_" + c, ""),
                    }
                    for c in machine["capabilities"]
                },
            )
            payload["evidence"] = evidence
        api("lc-activate", method="POST", pk=machine["id"], data=payload)
        return api.redirect("Qualification recorded.", machine=machine["id"])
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
    titles = {str(d["id"]): d["title"] for d in definitions}
    devices_by_id = {str(d["id"]): d["name"] for d in dashboard["devices"]}
    context["history"] = [
        {
            **row,
            "machine_name": devices_by_id.get(str(row["device_id"])),
            "definition_name": titles.get(
                str(row["definition_id"]), row["definition_id"]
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
        _fail("Update this instrument’s activity-based mappings in Machine setup.")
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


def page_context(request, tab, dashboard, api):
    machine_id = request.GET.get("machine", "")
    if tab == "machine-setup":
        return _machine_page(
            dashboard,
            api,
            _machine(dashboard, machine_id),
            request.GET.get("title", "")[:160],
        )
    if tab == "facility-setup":
        return _facility_page(dashboard, machine_id, request.GET.get("profile", ""))
    return _mapping_page(dashboard, api, machine_id, request.GET.get("title", "")[:160])


def action(request, tab, dashboard, api):
    if tab == "machine-setup":
        return _machine_action(request, dashboard, api)
    if tab == "facility-setup":
        return _facility_action(request, dashboard, api)
    return _mapping_action(request, dashboard, api)
