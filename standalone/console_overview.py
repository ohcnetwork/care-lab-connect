"""Presentation of the scoped dashboard for the bench overview."""

from .console_setup import gateway_online
from .tasks import worker_running
from .templatetags.console_display import display_time, status_label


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
                "Check that it is switched on and connected to the network.",
                "next": "See lab PCs",
                "url": api.url(tab="settings") + "#gateways-heading",
            }
    for d in dashboard["devices"]:
        t, c = d["telemetry"], d["connection"]
        if str(d["gateway_id"]) not in online:
            continue
        refused = t.get("refused_peer")
        if t.get("last_error") == "port_in_use" and not t.get("listening"):
            problem, action = "Port blocked", "Fix port"
            detail = (
                f"Another program on the lab PC is using {c['listen']}, "
                "so no results can arrive from this analyzer."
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
                f"is set to {c['peer_ip']}. Its results are refused until they match."
            )
        elif d["silent_minutes"] is not None:
            problem, action = (
                f"No results for {d['silent_minutes']} min",
                "Check connection",
            )
            detail = (
                "If samples were run, check that the analyzer is on and its cable is in. "
                "Check the middleware is open."
            )
        else:
            continue
        yield {
            "problem": problem,
            "instrument": d["name"],
            "detail": detail,
            "next": action,
            "url": api.url(tab="settings", machine=d["id"], step=2),
        }


def page_context(request, tab, dashboard, api):
    devices = dashboard["devices"]
    names = {str(d["id"]): d["name"] for d in devices}
    last_seen = {str(g["id"]): g["last_seen"] for g in dashboard["gateways"]}
    issues = list(_faults(dashboard, api))
    held = set()
    for issue in dashboard["exceptions"]:
        if not issue["open"]:
            continue
        if issue["code"] == "clinical_review":
            # Held results are reviewed by sample in Clinical review; one row per analyzer.
            if issue["device_id"] in held:
                continue
            held.add(issue["device_id"])
            issue["detail"] = "Results are held for a decision. Review them by sample."
        issues.append(
            {
                **issue,
                "problem": status_label(issue["code"]),
                "instrument": names.get(str(issue["device_id"]), "Unassigned"),
            }
        )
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
