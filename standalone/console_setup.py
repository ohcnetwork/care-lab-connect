"""Server-rendered operator forms for instrument configuration and qualification."""

import hashlib
from datetime import timedelta
from itertools import count
from typing import Any, Never

from django.contrib import messages
from django.core import signing
from django.utils import timezone

from labconnect.protocol import get_profile

from .activity_config import (
    MANUAL,
    current_bindings,
    expectations,
    tested_in,
    unusual_matches,
)
from .console import ConsoleError
from .models import ActivityBinding, Device, Issue, recent_results
from .operators import operator_identifier
from .setup_views import can_go_live, go_live_blockers
from .templatetags.console_display import timestamp

# Simulated analyzers, offered only with demo data.
REFERENCE_IDS = ("cbc-hl7-v1", "chem-astm-v1")
PROFILE_IDS = (
    *REFERENCE_IDS,
    "adx-heme-340-v1",
    "adx-autochem-200-v1",
    "erba-h560-v1",
)
MODES = {
    "query": "Analyzer looks up orders by barcode",
    "push": "Orders sent automatically",
    "results": "Results only",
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
    "save-setup",
    "edit-selection",
}
SIGNOFF_LIMIT = 10 * 1024 * 1024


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
    context["revoked"] = state == "revoked"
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


def _payload(state):
    """What the operator has picked, as the API previews and saves it."""
    return {
        "activities": [{"id": a["id"], "slug": a["slug"]} for a in state["selected"]],
        "overrides": [
            {
                "definition_id": key.partition("|")[0],
                "component_code": key.partition("|")[2],
                "source_code": value,
            }
            for key, value in state["picks"].items()
            if value and not key.startswith("specimen|")
        ],
        "specimens": [
            {"care_code": key.removeprefix("specimen|"), "specimen": value}
            for key, value in state["picks"].items()
            if value and key.startswith("specimen|")
        ],
    }


def _review(request, dashboard, api, machine, state):
    plan = api.post("lc-activity-preview", pk=machine["id"], data=_payload(state))
    # With one machine specimen there is nothing to choose: use it and preview again.
    only = plan["specimen_options"]
    unset = {
        "specimen|" + spec["type"]
        for panel in plan["activities"]
        for spec in panel["specimens"]
        if spec["choosable"] and not spec["machine"]
    } - state["picks"].keys()
    if len(only) == 1 and unset:
        state["picks"].update(dict.fromkeys(unset, only[0]))
        plan = api.post("lc-activity-preview", pk=machine["id"], data=_payload(state))
    choices = {}
    shown = {}
    for panel in plan["activities"]:
        for spec in panel["specimens"]:
            if spec["choosable"]:
                key = "specimen|" + spec["type"]
                spec["chosen"] = state["picks"].get(key) or next(
                    iter(spec["machine"]), ""
                )
                choices[key] = spec["chosen"]
        for row in panel["observations"]:
            if row.get("reason"):
                shown[row["title"] + " — " + row["reason"]] = row["title"]
            # Every row can be marked as not sent by this machine.
            choices[row["key"]] = row["source_code"] or ""
    # The row already shows its reason; the summary only names it.
    plan["blockers"] = [shown.get(b, b) for b in plan["blockers"]]
    matched = set(choices.values())
    device = Device.objects.get(pk=machine["id"])
    ignored = device.ignored_codes
    received = {code for r in recent_results(device) for code, _, _ in r["carried"]}
    unmatched = (
        [
            a["code"]
            for a in get_profile(machine["profile"])["assays"]
            if a["code"] not in matched
        ]
        if state["selected"]
        else []
    )
    state.update(
        user=str(request.user.pk),
        machine=str(machine["id"]),
        choices=choices,
        token=plan["preview_token"],
        revision=plan["expected_revision"],
        blocked=bool(plan["blockers"]),
        unusual=any(
            row["status"] == "check"
            for panel in plan["activities"]
            for row in panel["observations"]
        ),
        unmatched=unmatched,
    )
    context = _machine_page(
        dashboard, api, machine, state["query"], state["selected"], catalog=False
    )
    context.update(
        plan=plan,
        manual=MANUAL,
        unusual=state["unusual"],
        review_state=_stamp(state, "setup-review"),
        ignore_received=[
            {"code": c, "ignored": c in ignored} for c in unmatched if c in received
        ],
        ignore_all=",".join(c for c in unmatched if c in received),
        ignore_other=[
            {"code": c, "ignored": c in ignored} for c in unmatched if c not in received
        ],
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
    revision = machine["activity_revision"]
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
        if not selected and not machine["activities"]:
            _fail("Choose at least one CARE test for this analyzer.")
        state = {"selected": selected, "picks": {}, "query": query}
        return _review(request, dashboard, api, machine, state)
    state = _unstamp(post.get("review_state", ""), "setup-review")
    if state["user"] != str(request.user.pk) or state["machine"] != str(machine["id"]):
        _fail("Review the selected machine with the current operator account.")
    choices = _choices(post)
    changed = choices != state["choices"]
    # The API recognizes an exact approval replay after a successful write.
    # A fresh review may only be constructed from the currently displayed revision.
    if (changed or op == "edit-selection") and revision != state["revision"]:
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
    ticked = ",".join(post.getlist("ignore")).split(",")
    _save_ignored(api, machine, state.get("unmatched", []), ticked)
    unsure = state["unusual"] and post.get("confirm_match") != "yes"
    # A save on a blocked review re-checks it rather than failing at the API.
    if changed or state["blocked"] or unsure:
        state["picks"].update(choices.items() - state["choices"].items())
        context = _review(request, dashboard, api, machine, state)
        # A change that checks out clean saves in the same click.
        if state["selected"] and not state["blocked"] and not state["unusual"]:
            return _approve(api, machine, state)
        context["setup_notice"] = (
            "Not saved yet. Fix the points listed above the Save button, then save."
            if state["blocked"]
            else "Not saved yet. Look at each match marked Check this match. "
            "If it is right, tick the box above the Save button, then save."
        )
        return context
    if not state["selected"] and post.get("confirm_release") != "yes":
        _fail("Confirm removing all tests before saving.")
    return _approve(api, machine, state)


def _save_ignored(api, machine, shown, ticked):
    """Ignore the ticked analyzer tests among those shown; leave the rest as saved."""
    before = Device.objects.get(pk=machine["id"]).ignored_codes
    after = sorted((set(before) - set(shown)) | (set(ticked) & set(shown)))
    if after != sorted(before):
        api.post("lc-ignore", pk=machine["id"], data={"codes": after})


def _approve(api, machine, state):
    api.post(
        "lc-activity-approve",
        pk=machine["id"],
        data={
            **_payload(state),
            "expected_revision": state["revision"],
            "preview_token": state["token"],
        },
    )
    name = machine["name"]
    if not state["selected"]:
        warning = f"Saved. {name} has no CARE tests now, so its results are not going to CARE."
    elif (
        machine["status"] != "draft"
        and Device.objects.get(pk=machine["id"]).status == "draft"
    ):
        warning = (
            f"Saved. {name} is no longer live, so its results are not going to CARE. "
            "Check a sample that has the new tests in step 4, then go live again."
        )
    else:
        return api.redirect("Test names and units saved.", machine=machine["id"])
    messages.warning(api.request, warning)
    return api.redirect(machine=machine["id"])


def gateway_online(gateway):
    """Heard from in the last two minutes; the gateway checks in every few seconds."""
    seen = timestamp(gateway["last_seen"])
    return bool(seen) and timezone.now() - seen < timedelta(minutes=2)


def _program(post):
    """The typed path; Windows' own "Copy as path" puts quotes around it."""
    return post.get("program", "").strip().strip('"')


def _step(machine):
    """The first unfinished setup step for a bound analyzer."""
    if not machine["activities"]:
        return 3
    if machine["status"] == "draft":
        return 5 if machine["commissioning"].get("complete") else 4
    return 5


def _screen(api, title, **context):
    """A screen opened from Settings, with its way back."""
    back = {"url": api.url(), "label": "Settings"}
    return {"title": title, "back": back, **context}


def _overview(dashboard, api):
    holds: dict[str, dict[str, Any]] = {}
    for d in dashboard["devices"]:
        hold = holds.setdefault(
            d["profile"],
            {"id": d["profile"], "names": [], "paused": d["profile_paused"]},
        )
        hold["names"].append(d["name"])
    return {
        "analyzers": [
            {**d, "next": STEPS[_step(d) - 1], "url": api.url(machine=d["id"])}
            for d in dashboard["devices"]
        ],
        "add_url": api.url(add=1),
        "connect_url": api.url(connect=1),
        "matches_url": api.url(matches=1),
        "holds": list(holds.values()),
        "online": [str(g["id"]) for g in dashboard["gateways"] if gateway_online(g)],
    }


def _analyzer_page(dashboard, api, params, catalog=True, step=None):
    identity = params.get("machine", "")
    machine = (
        _find(dashboard["devices"], identity, "Choose a machine at this facility.")
        if identity
        else None
    )
    gateways = [
        {**g, "online": gateway_online(g)}
        for g in dashboard["gateways"]
        if not g["revoked"]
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
        live = machine["status"] != "draft"
        matched = bool(machine["activities"])
        tested = machine["commissioning"].get("complete", False)
        done[2:] = [matched, tested or live, live and matched]
    lab_pc = str(machine["gateway_id"]) if machine else ""
    listen = machine["connection"].get("listen", "") if machine else ""
    context = {
        **_screen(api, machine["name"] if machine else "Add an analyzer"),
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
        "lis_host": listen.rpartition(":")[0],
        "lis_port": listen.rpartition(":")[2],
        "available_gateways": gateways,
        "lab_pc_online": any(g["online"] and str(g["id"]) == lab_pc for g in gateways),
        "connect_url": api.url(connect=1),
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
        demo = dashboard["demo"]
        if not params.get("profile"):
            context["profiles"] = [
                _profile(i) for i in PROFILE_IDS if demo or i not in REFERENCE_IDS
            ]
            return context
        profile = _profile(params["profile"])
        modes = [
            (key, label, can_go_live(profile["id"], key, demo))
            for key, label in MODES.items()
            if profile["capabilities"][key]["supported"]
        ]
        used = {d["connection"].get("listen") for d in dashboard["devices"]}
        context.update(
            profile=profile,
            model_url=api.url(add=1, step=2),
            modes=modes,
            default_mode=next((key for key, _, ready in modes if ready), ""),
            default_listen=next(
                address
                for port in count(2575)
                if (address := f"0.0.0.0:{port}") not in used
            ),
        )
        return context
    model = _profile(machine["profile"])
    query = params.get("title", "")[:160]
    context.update(
        _machine_page(dashboard, api, machine, query, catalog=catalog and step == 3)
    )
    gateway_names = {str(g["id"]): g["name"] for g in dashboard["gateways"]}
    device = Device.objects.get(pk=machine["id"])
    if step in {3, 4}:
        context.update(_results_context(device, step))
    if step in {4, 5}:
        context["unusual_matches"] = unusual_matches(device)
    if step == 4:
        failed = (
            Issue.objects.filter(device=device, open=True, code="commissioning_parse")
            .order_by("-created_at")
            .first()
        )
        read = context["test_receipts"]
        if failed and (not read or failed.created_at > read[0]["received_at"]):
            context["unreadable"] = failed
    if step == 5 and machine["status"] == "draft":
        level = "simulated" if dashboard["demo"] else "bench_verified"
        context["live_blockers"] = go_live_blockers(device, level)
        context["received_unmatched"] = _results_context(device, 3)[
            "received_unmatched"
        ]
    context.update(
        gateway_name=gateway_names.get(str(machine["gateway_id"])),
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


def _results_context(device, step):
    """What recent results carry, against the tests matched in step 3."""
    results = recent_results(device)
    expects = expectations(current_bindings(device))
    required = set(expects)
    if step == 3:
        received = {code for r in results for code, _, _ in r["carried"]}
        return {
            "received_unmatched": sorted(
                received - {code for code, _, _ in required} - set(device.ignored_codes)
            ),
            "matched_unreceived": [
                {"code": key[0], "expects": expects[key]}
                for key in sorted(required)
                if key[0] not in received
            ],
        }
    missing = required - tested_in(device.commissioning)
    return {
        "still_missing": [
            {"key": key, "expects": expects[key]} for key in sorted(missing)
        ],
        "test_receipts": [
            {
                **r,
                "covers": sorted({code for code, _, _ in r["carried"] & required}),
                "complete": bool(missing) and missing <= r["carried"],
            }
            for r in results
        ],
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
        {
            "inspect-receipt": "review",
            "test-copy": "review",
            "activate": "approve",
        }.get(op, "manage"),
    )
    if op == "enroll":
        issue = api.post("lc-enroll", data={"name": post.get("name", "")})
        return _screen(api, "New connection code", issued=issue)
    if op in {"rotate", "revoke", "confirm-rotate", "confirm-revoke"}:
        gateway = _find(
            dashboard["gateways"],
            post.get("gateway"),
            "Select a gateway at this facility.",
        )
        if op in {"rotate", "revoke"}:
            title = (
                "Issue a new connection code for" if op == "rotate" else "Disconnect"
            )
            return _screen(
                api,
                f"{title} {gateway['name']}?",
                confirm_gateway=gateway,
                gateway_operation=op,
            )
        action_name = op.removeprefix("confirm-")
        result = api.post("lc-" + action_name, pk=gateway["id"])
        if action_name == "rotate":
            return _screen(api, "New connection code", issued=result)
        return api.redirect("Lab PC disconnected.")
    if op == "order-locations":
        api.post(
            "lc-order-locations",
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
        return api.redirect("Order locations saved.", **where, step=2)
    if op == "bind":
        profile = _profile(post.get("profile"))
        mode = post.get("mode", "")
        connection = (
            {"transport": "astm-serial", "port": post.get("port", ""), "baud": 9600}
            if profile["transport"] == "serial-astm"
            else {
                "transport": "astm-tcp"
                if profile["transport"] == "tcp-astm"
                else "mllp",
                "listen": post.get("listen", "").strip(),
                "peer_ip": post.get("peer_ip", "").strip(),
            }
        )
        if program := _program(post):
            connection["program"] = program
        if mode == "push":
            connection["push_address"] = post.get("push_address", "").strip()
        device = api.post(
            "lc-devices",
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
        api.post("lc-profile-pause", profile=profile["id"], data={"paused": value})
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
        api.post("lc-pause", pk=machine["id"], data={"paused": value})
        return api.redirect(
            "Analyzer paused." if value else "Analyzer resumed.",
            machine=machine["id"],
            step=request.GET.get("step", ""),
        )
    if op == "edit-connection":
        connection = {
            key: post[key].strip() for key in ("listen", "peer_ip") if key in post
        }
        moved = any(machine["connection"].get(k) != v for k, v in connection.items())
        if "program" in post:
            connection["program"] = _program(post)
        api.post("lc-connection", pk=machine["id"], data={"connection": connection})
        back = post.get("step", "")
        return api.redirect(
            "Connection saved. The lab PC picks it up within a minute."
            + (
                " Results sent before that did not arrive: send them again from the analyzer."
                if moved
                else ""
            ),
            machine=machine["id"],
            **({"step": back} if back in {"2", "4"} else {}),
        )
    if op == "inspect-receipt":
        api.post(
            "lc-commission",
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
        api.post("lc-test-copy", pk=receipt["id"], data={"sample_id": sample_id})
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
            digest = hashlib.file_digest(signoff, "sha256").hexdigest()
            payload["evidence"] = {
                "host_mode": MODES[machine["mode"]],
                "date": timezone.localdate().isoformat(),
                "record": "urn:sha256:" + digest,
                "sha256": digest,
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
        api.post("lc-activate", pk=machine["id"], data=payload)
        # Step 5 itself says the analyzer is live; no banner on top of it.
        return api.redirect(machine=machine["id"])
    _fail("Choose a settings action.")


def _hold(post):
    if post.get("paused") not in {"yes", "no"}:
        _fail("Choose whether to pause or resume operation.")
    return post["paused"] == "yes"


def _mapping_page(dashboard, api):
    titles = {}
    if dashboard["mappings"] and dashboard["permissions"]["approve"]:
        definitions = api("lc-definitions", query={"title": ""})["results"]
        titles = {str(d["id"]): d["title"] for d in definitions}
    devices = {str(d["id"]): d["name"] for d in dashboard["devices"]}
    used = {
        i
        for b in ActivityBinding.objects.filter(
            device__in=devices, retired_at__isnull=True
        )
        for assay in b.assays.values()
        for i in assay.get("mapping_ids", [])
    }
    return {
        "matches": True,
        "history": [
            {
                **row,
                "in_use": str(row["id"]) in used,
                "machine_name": devices.get(str(row["device_id"])),
                "definition_name": titles.get(
                    str(row["definition_id"]), "CARE test not found"
                ),
            }
            for row in sorted(
                dashboard["mappings"],
                key=lambda m: devices.get(str(m["device_id"])) or "",
            )
        ],
    }


def page_context(request, tab, dashboard, api, catalog=True, step=None):
    params = request.GET.copy()
    if request.method == "POST" and request.POST.get("machine"):
        params["machine"] = request.POST["machine"]
    if params.get("matches"):
        return _screen(api, "Approved matches", **_mapping_page(dashboard, api))
    if params.get("connect"):
        return _screen(api, "Connect another lab PC", connect=True)
    if not params.get("machine") and not params.get("add"):
        return _overview(dashboard, api)
    context = _analyzer_page(dashboard, api, params, catalog, step)
    # Waiting for the analyzer's first result: look again without a click.
    if (
        context["step"] == 4
        and request.method == "GET"
        and not context.get("test_receipts")
    ):
        context["auto_refresh"] = True
    return context


def action(request, tab, dashboard, api):
    step = None
    if request.POST.get("action") in MACHINE_ACTIONS:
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
