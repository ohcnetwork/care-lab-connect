"""Clinical console forms reuse the same facility-scoped API operations as the gateway console."""

from urllib.parse import urlsplit
from uuid import UUID

from . import site
from .clinical_views import rows as clinical_rows
from .console import ConsoleError
from .models import Assignment
from .operators import tenant

STATUS = {
    "available": "Available",
    "claimed": "Claimed by gateway",
    "sent": "Worklist presented",
    "transmitting": "Delivery in progress",
    "acknowledged": "Instrument accepted",
    "unknown": "Outcome unknown",
    "reconciliation": "Needs reconciliation",
    "reconciled": "Reconciled",
    "completed": "Completed",
    "rejected": "Instrument rejected",
    "canceled": "Canceled",
}
SOURCE_STATUS = {
    "P": "Preliminary (P)",
    "F": "Final at instrument (F)",
    "C": "Correction (C)",
}
REPEATABLE = {"completed", "reconciled", "rejected"}
UNCERTAIN = {"unknown", "reconciliation", "rejected"}


def identifier(value):
    try:
        return str(UUID(str(value)))
    except (ValueError, TypeError):
        raise ConsoleError(400, "Choose a valid record.") from None


def permission(dashboard, role):
    if not dashboard["permissions"].get(role):
        raise ConsoleError(403, "Access to this facility operation is not authorized.")


def care_origin():
    configured = site.current()["web_url"]
    try:
        url = urlsplit(configured or "")
    except ValueError:
        return ""
    if (
        url.scheme not in {"https", "http"}
        or not url.hostname
        or url.username
        or url.password
        or url.query
        or url.fragment
    ):
        return ""
    return configured.rstrip("/")


def report_link(origin, facility, patient, report):
    if not origin or not patient or not report:
        return ""
    return f"{origin}/facility/{facility}/patient/{identifier(patient)}/diagnostic_reports/{identifier(report)}"


def bench_names(dashboard):
    return {str(d["id"]): d["name"] for d in dashboard["devices"]}


def work_context(dashboard, api, *, search="", instrument=""):
    devices = {str(d["id"]): d for d in dashboard["devices"]}
    reports: dict[str, dict[str, dict]] = {}
    origin = care_origin()
    facility = identifier(site.current()["facility_id"])
    for item in dashboard["clinical_links"]:
        work, report = (
            str(item["assignment_id"]),
            str(item["observation__diagnostic_report__external_id"]),
        )
        patient = item["observation__patient__external_id"]
        reports.setdefault(work, {})[report] = {
            "id": report,
            "url": report_link(origin, facility, patient, report),
        }
    result = []
    for item in dashboard["assignments"]:
        device_id = str(item["device_id"])
        if (
            instrument
            and device_id != instrument
            or search.casefold() not in item["accession"].casefold()
        ):
            continue
        device = devices.get(device_id, {})
        assays = item["assays"]
        requests = [
            item["service_request_id"],
            *[a.get("service_request_id") for a in assays if isinstance(a, dict)],
        ]
        order_urls = [
            f"{origin}/facility/{facility}/service_requests/{identifier(v)}"
            for v in dict.fromkeys(requests)
            if origin and v
        ]
        result.append(
            {
                **item,
                "instrument": device.get("name", "Instrument unavailable"),
                "assay_codes": [
                    a.get("code", "") if isinstance(a, dict) else a for a in assays
                ],
                "order_urls": order_urls,
                "reports": list(reports.get(str(item["id"]), {}).values()),
                "status_label": STATUS.get(
                    item["status"], item["status"].replace("_", " ").capitalize()
                ),
                "can_send": dashboard["permissions"]["review"]
                and item["status"] == "available"
                and "push" in device.get("capabilities", [])
                and (device.get("automation") or {}).get("state", "legacy") == "legacy",
                "can_rerun": dashboard["permissions"]["review"]
                and item["status"] in REPEATABLE,
            }
        )
    return {
        "work_rows": result,
        "search": search,
        "instrument": instrument,
        "section_url": api.url(),
    }


def review_context(dashboard, api):
    permission(dashboard, "review")
    names = bench_names(dashboard)
    return {
        "cases": [
            {
                **row,
                "instrument": names.get(
                    str(row["device_id"]), "Instrument unavailable"
                ),
            }
            for row in api("standalone-clinical-cases")
        ],
        "section_url": api.url(),
    }


def case_context(api, candidate):
    case = api("standalone-clinical-decision", analyte_id=identifier(candidate))
    case["source_status"] = SOURCE_STATUS.get(
        case["source"].get("status"), case["source"].get("status", "")
    )
    source = case["source"]
    case["proposed_value"] = source.get("raw_value") or (
        str(source.get("comparator") or "") + str(source["value"])
        if source.get("value") not in (None, "")
        else "Missing"
    )
    # A held result may point at a manual or signed native observation whose
    # report does not appear among the dashboard's successfully posted results.
    references = (
        clinical_rows(site.current()["facility_id"])
        .filter(pk=case["id"])
        .values("patient_id", "report_id", "assignment__service_request_id")
        .first()
    )
    if references:
        origin = care_origin()
        facility = identifier(site.current()["facility_id"])
        case["native_report"] = report_link(
            origin, facility, references["patient_id"], references["report_id"]
        )
        if origin and references["assignment__service_request_id"]:
            case["native_order"] = (
                f"{origin}/facility/{facility}/service_requests/{references['assignment__service_request_id']}"
            )
    return {"case": case}


def issue_context(dashboard, value):
    permission(dashboard, "review")
    target = identifier(value)
    issue = next(
        (
            row
            for row in dashboard["exceptions"]
            if str(row["id"]) == target and row["open"]
        ),
        None,
    )
    if not issue:
        raise ConsoleError(
            404, "This exception is no longer open in the facility worklist."
        )
    if issue["code"] == "clinical_review":
        raise ConsoleError(
            409, "Open Clinical review to record a decision about this result."
        )
    assignment_status = next(
        (
            r["status"]
            for r in dashboard["assignments"]
            if str(r["id"]) == str(issue["assignment_id"])
        ),
        None,
    )
    if issue["assignment_id"] and assignment_status is None:
        # An open exception can outlive the dashboard's recent assignment list.
        assignment_status = (
            Assignment.objects.filter(
                pk=issue["assignment_id"],
                device__gateway__facility_id=site.facility_id(),
                device__gateway__tenant=tenant(),
            )
            .values_list("status", flat=True)
            .first()
        )
    return {
        "issue": issue,
        "uncertain_issue": assignment_status in UNCERTAIN,
        "issue_instrument": bench_names(dashboard).get(
            str(issue["device_id"]), "Instrument unavailable"
        ),
    }


def page_context(request, tab, dashboard, api):
    if tab == "clinical-review":
        context = review_context(dashboard, api)
        if selected := request.GET.get("case"):
            context.update(case_context(api, selected))
        return context
    context = work_context(dashboard, api)
    if selected := request.GET.get("issue"):
        context.update(issue_context(dashboard, selected))
    return context


def find_tube(api, posted):
    tube = api(
        "standalone-clinical-tube",
        method="POST",
        data={"accession": posted.get("accession", "")},
    )
    if expected := posted.get("specimen_id"):
        if str(tube["specimen_id"]) != identifier(expected):
            raise ConsoleError(
                409,
                "The scan now resolves to a different specimen. Scan the tube again.",
            )
    return tube


def tube_context(api, posted, dashboard):
    permission(dashboard, "approve")
    tube = find_tube(api, posted)
    orders = api(
        "standalone-clinical-orders", query={"encounter": str(tube["encounter_id"])}
    )["results"]
    # Include the original order even if it has disappeared from the active list.
    if not any(str(o["id"]) == str(tube["service_request_id"]) for o in orders):
        orders = [
            api("standalone-clinical-order", order_id=tube["service_request_id"]),
            *orders,
        ]
    selected = identifier(
        posted.get("service_request_id") or tube["service_request_id"]
    )
    order = next((o for o in orders if str(o["id"]) == selected), None)
    if not order:
        raise ConsoleError(
            409, "Select an order that belongs to the scanned specimen's encounter."
        )
    assays = []
    if slug := (order.get("activity_definition") or {}).get("slug"):
        assays = api("standalone-clinical-panel", slug=slug)[
            "observation_result_requirements"
        ]
    return {
        "tube": tube,
        "tube_orders": orders,
        "selected_order": selected,
        "tube_assays": assays,
        "routing_devices": [
            d
            for d in dashboard["devices"]
            if not d["paused"]
            and d["status"] != "draft"
            and (d.get("automation") or {}).get("state") != "revoked"
        ],
    }


def action(request, tab, dashboard, api):
    posted = request.POST
    name = posted.get("action", "")
    if tab == "clinical-review":
        permission(dashboard, "review")
        selected = identifier(posted.get("analyte_id"))
        if name == "case-preview":
            return {**review_context(dashboard, api), **case_context(api, selected)}
        if name == "case-decision":
            api(
                "standalone-clinical-decision",
                method="POST",
                analyte_id=selected,
                data={
                    "action": posted.get("decision", ""),
                    "note": posted.get("note", ""),
                    "preview": posted.get("preview", ""),
                },
            )
            return api.redirect("Clinical review decision recorded.")
        raise ConsoleError(400, "Unknown clinical review action.")
    if name == "filter-work":
        return work_context(
            dashboard,
            api,
            search=posted.get("search", "")[:255],
            instrument=posted.get("instrument", ""),
        )
    if name in {"find-tube", "load-assays"}:
        return {**work_context(dashboard, api), **tube_context(api, posted, dashboard)}
    if name in {"aliases", "tube-links", "routes"}:
        permission(dashboard, "approve")
        tube = find_tube(api, posted)
        data = {"specimen_id": tube["specimen_id"]}
        if name == "aliases":
            data["alias"] = posted.get("alias", "")
        else:
            data["service_request_id"] = identifier(posted.get("service_request_id"))
            if name == "routes":
                data.update(
                    definition_id=identifier(posted.get("definition_id")),
                    device_id=identifier(posted.get("device_id")),
                )
                if not any(
                    str(d["id"]) == data["device_id"]
                    and not d["paused"]
                    and d["status"] != "draft"
                    and (d.get("automation") or {}).get("state") != "revoked"
                    for d in dashboard["devices"]
                ):
                    raise ConsoleError(409, "Select an active destination instrument.")
        api("standalone-clinical-association", method="POST", kind=name, data=data)
        return api.redirect(
            {
                "aliases": "Short barcode approved.",
                "tube-links": "Order associated with this specimen.",
                "routes": "Assay route saved.",
            }[name]
        )
    if name == "provenance":
        report = identifier(posted.get("report"))
        rows = api("standalone-clinical-provenance", query={"report": report})
        for row in rows:
            row["source_status"] = SOURCE_STATUS.get(
                row["source"].get("status"), row["source"].get("status", "")
            )
        return {
            **work_context(dashboard, api),
            "show_provenance": True,
            "provenance_rows": rows,
        }
    permission(dashboard, "review")
    if name in {"review-issue", "resolve"}:
        issue = identifier(posted.get("issue_id"))
        current = issue_context(dashboard, issue)
        if name == "review-issue":
            return {**work_context(dashboard, api), **current}
        api(
            "lc-resolve",
            method="POST",
            pk=issue,
            data={
                "reason": posted.get("reason", ""),
                "disposition": posted.get("disposition", "reviewed"),
            },
        )
        return api.redirect("Exception decision recorded.")
    if name in {"send", "prepare-rerun", "rerun"}:
        pk = identifier(posted.get("assignment_id"))
        context = work_context(dashboard, api)
        work = next((r for r in context["work_rows"] if str(r["id"]) == pk), None)
        if not work or not work["can_send" if name == "send" else "can_rerun"]:
            raise ConsoleError(
                409, "Refresh the worklist and check this assignment's current status."
            )
        if name == "prepare-rerun":
            return {**context, "repeat_work": work}
        if name == "rerun":
            api(
                "lc-rerun",
                method="POST",
                pk=pk,
                data={"reason": posted.get("reason", "")},
            )
            return api.redirect("A separate rerun was authorized.")
        api("lc-send", method="POST", pk=pk, data={})
        return api.redirect("Order queued for the instrument.")
    raise ConsoleError(400, "Unknown worklist action.")
