"""Presentation of the scoped dashboard for the bench overview."""

from .console_setup import gateway_online
from .tasks import worker_running
from .templatetags.console_display import display_time, status_label

RESEND = "Results sent meanwhile did not arrive: send them again from the analyzer."
# Lab Connect closes these itself once it gets through.
CLEARS_ITSELF = {"worker_retry", "work_sync_failed", "order_sync_failed"}
CHECK_TESTS = {"activity_changed", "missing_mapping"}


def _faults(dashboard, api):
    """Connection faults, one per cause, each with the screen that fixes it."""
    online = set()
    for g in dashboard["gateways"]:
        if gateway_online(g):
            online.add(str(g["id"]))
            continue
        names = [
            d["name"]
            for d in dashboard["devices"]
            if str(d["gateway_id"]) == str(g["id"]) and d["status"] != "draft"
        ]
        if names and not g["revoked"]:
            yield {
                "problem": "Lab PC not responding",
                "instrument": ", ".join(names),
                "detail": f"{g['name']} was last heard from at {display_time(g['last_seen'])}. "
                "Restart that computer and sign in to Windows. If this is still here "
                f"after 10 minutes, call support. {RESEND}",
                "next": "Restart the lab PC",
            }
    for d in dashboard["devices"]:
        t, c = d["telemetry"], d["connection"]
        if str(d["gateway_id"]) not in online:
            continue
        refused = t.get("refused_peer")
        # A late report can outlive the setting it was about.
        watched = c.get("program") and d["status"] != "draft" and not d["paused"]
        program = t.get("program") if watched else ""
        url = api.url(tab="settings", machine=d["id"], step=2)
        if t.get("last_error") == "port_in_use" and not t.get("listening"):
            problem, action = "Port blocked", "Fix port"
            detail = (
                f"Another program on the lab PC is using {c['listen']}, often the "
                f"analyzer company's own software. Close that program. {RESEND}"
            )
        elif t.get("last_error") == "listen_failed" and not t.get("listening"):
            problem, action = "Wrong listen address", "Fix address"
            detail = (
                f"The lab PC can't listen on {c['listen']}, "
                "so no results can arrive from this analyzer."
            )
        elif refused and refused != c.get("peer_ip") and not t.get("connected"):
            problem, action = "Address does not match", "Fix address"
            detail = (
                f"A device at {refused} tried to connect, but this analyzer "
                f"is set to {c['peer_ip']}. Its results are refused until they match. {RESEND}"
            )
        elif program == "closed":
            problem, action = "Analyzer company's program is closed", "Open the program"
            url, program_name = "", c["program"].rpartition("\\")[2]
            detail = (
                f"Open {program_name} on the lab PC. Results can't arrive from this "
                "analyzer while it is closed. If samples were run meanwhile, check that "
                "their results came in."
            )
        elif program == "missing":
            problem, action = "Analyzer company's program not found", "Fix path"
            detail = (
                f"There is no {c['program']} on the lab PC, and no program with that "
                "name is running. Correct the path, or clear it if the lab no longer uses it."
            )
        elif d["source_paused"] and d["queue_depth"]:
            problem, action = "Paused with results waiting", "Open analyzer"
            detail = (
                "Its results are kept here and not sent to CARE until you resume it."
            )
        elif d["silent_minutes"] is not None:
            problem, action = (
                f"No results for {d['silent_minutes']} min",
                "Check connection",
            )
            detail = (
                "If samples were run, check that the analyzer is on, its network cable is in "
                "and the analyzer company's program on this PC is open. "
                "If none were run, ignore this."
            )
        else:
            continue
        yield {
            "problem": problem,
            "instrument": d["name"],
            "detail": detail,
            "next": action,
            "url": url,
        }


def page_context(request, tab, dashboard, api):
    devices = dashboard["devices"]
    names = {str(d["id"]): d["name"] for d in devices}
    last_seen = {str(g["id"]): g["last_seen"] for g in dashboard["gateways"]}
    issues = list(_faults(dashboard, api))
    listed = set()
    for issue in dashboard["exceptions"]:
        if not issue["open"]:
            continue
        code, device = issue["code"], issue["device_id"]
        if code == "clinical_review" and not issue["readable"]:
            code = "unreadable"
        row = {
            **issue,
            "problem": status_label(code),
            "instrument": names.get(str(device), "Unassigned"),
            "done": code not in CLEARS_ITSELF,
        }
        if code in {"clinical_review", "worker_retry"}:
            # One row per analyzer, however many samples it holds.
            if (code, device) in listed:
                continue
            listed.add((code, device))
        if code == "clinical_review":
            row.update(
                detail="Lab Connect was not sure about these, so they are not in CARE yet.",
                next="Review by sample",
                url=api.url(tab="clinical-review"),
                done=False,
            )
        elif code == "worker_retry":
            row["detail"] += " Nothing is lost, and the samples need no second run."
        elif code == "unreadable":
            when = display_time(issue["created_at"])
            row["detail"] = f"Received {when}. {issue['detail']}"
        elif code == "shared_sample_id":
            row.update(next="Open held samples", url=api.url(tab="clinical-review"))
        elif code in CHECK_TESTS:
            row.update(
                next="Check tests", url=api.url(tab="settings", machine=device, step=3)
            )
        issues.append(row)
    # Results that can't reach CARE come before single samples.
    issues.sort(key=lambda i: i.get("code") not in {None, "worker_retry"})
    return {
        "worker_stopped": bool(devices) and not worker_running(),
        "instruments": [
            {
                **d,
                "url": api.url(tab="settings", machine=d["id"]),
                "gateway_seen": last_seen.get(str(d["gateway_id"])),
                "takes_orders": bool({"push", "query"} & set(d["capabilities"])),
            }
            for d in devices
        ],
        "open_issues": issues,
        "recent_receipts": [
            {**r, "instrument": names.get(str(r["device_id"]), "Unassigned")}
            for r in dashboard["receipts"]
        ],
    }
