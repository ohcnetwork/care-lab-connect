"""Presentation of the scoped dashboard for the bench overview."""

from collections import Counter

from django.utils import timezone

from .templatetags.console_display import elapsed, timestamp


def page_context(request, tab, dashboard, api):
    devices = dashboard["devices"]
    names = {str(d["id"]): d["name"] for d in devices}
    last_seen = {str(g["id"]): g["last_seen"] for g in dashboard["gateways"]}
    issues = []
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
            {**issue, "instrument": names.get(str(issue["device_id"]), "Unassigned")}
        )
    counts = Counter(str(issue["device_id"]) for issue in issues)
    pending_since = [
        stamp for d in devices if (stamp := timestamp(d.get("oldest_pending")))
    ]
    return {
        "instruments": [
            {
                **d,
                "connected": d["telemetry"].get("connected"),
                "gateway_seen": last_seen.get(str(d["gateway_id"])),
                "open_issues": counts[str(d["id"])],
            }
            for d in devices
        ],
        "pending_count": sum(d["queue_depth"] for d in devices),
        "oldest_pending": elapsed(min(pending_since, default=None), timezone.now()),
        "open_issues": issues,
        "recent_receipts": [
            {**r, "instrument": names.get(str(r["device_id"]), "Unassigned")}
            for r in dashboard["receipts"]
        ],
    }
