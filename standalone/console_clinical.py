"""Clinical console forms reuse the same facility-scoped API operations as the gateway console."""

from itertools import groupby
from urllib.parse import urlsplit
from uuid import UUID

from django.conf import settings

from .clinical_results import REJECTED
from .clinical_views import rows as clinical_rows
from .console import ConsoleError
from .models import Assignment, Mapping

SOURCE_STATUS = {
    "P": "Preliminary (P)",
    "F": "Final from analyzer (F)",
    "C": "Correction (C)",
}
BATCH = {
    "dismiss": "dismissed and not sent to CARE",
    "document_amendment": "recorded as already corrected in CARE",
}
DECIDED = {
    "posted": "Result sent to CARE.",
    "dismissed": "Result dismissed. It was not sent to CARE.",
    "amendment_documented": "Recorded. Lab Connect did not change the report in CARE.",
}
BATCH_LIMIT = 50
REPEATABLE = {"completed", "reconciled", "rejected"}
UNCERTAIN = {"unknown", "reconciliation", "rejected"}


def identifier(value):
    try:
        return str(UUID(str(value)))
    except (ValueError, TypeError):
        raise ConsoleError(400, "Choose a valid record.") from None


def permission(dashboard, role):
    if not dashboard["permissions"].get(role):
        raise ConsoleError(403, "You do not have permission to do this.")


def care_origin():
    configured = getattr(settings, "CARE_WEB_URL", "")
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


def mapping_versions(ids):
    ids = [i for i in ids if i and i != "None"]
    return {
        str(pk): version
        for pk, version in Mapping.objects.filter(pk__in=ids).values_list(
            "pk", "version"
        )
    }


def bench_names(dashboard):
    return {str(d["id"]): d["name"] for d in dashboard["devices"]}


def work_context(dashboard, api, *, search="", instrument=""):
    devices = {str(d["id"]): d for d in dashboard["devices"]}
    reports: dict[str, dict[str, dict]] = {}
    origin = care_origin()
    facility = identifier(settings.LABCONNECT_FACILITY_ID)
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
        result.append(
            {
                **item,
                "instrument": device.get("name", "Analyzer unavailable"),
                "assay_codes": [a["code"] for a in item["assays"]],
                "order_url": f"{origin}/facility/{facility}/service_requests/{item['service_request_id']}"
                if origin
                else "",
                "reports": list(reports.get(str(item["id"]), {}).values()),
                # With results only, no order reaches the analyzer: just run the sample again.
                "can_rerun": dashboard["permissions"]["review"]
                and item["status"] in REPEATABLE
                and item["mode"] != "results",
            }
        )
    return {
        "work_rows": result,
        "search": search,
        "instrument": instrument,
        "section_url": api.url(),
    }


def review_context(dashboard, api, params):
    permission(dashboard, "review")
    names = bench_names(dashboard)
    accession, machine = params.get("sample"), params.get("machine")
    page = params.get("page", "")
    page = int(page) if page.isdigit() else 1
    search = params.get("q", "")[:255]
    found = {"q": search} if search else {}
    if accession and machine:
        machine = identifier(machine)
        cases = api(
            "standalone-clinical-sample",
            device_id=machine,
            query={"accession": accession},
        )
        here = {"sample": accession, "machine": machine, "page": page, **found}
        return {
            "title": f"Sample {accession} · {names.get(machine, 'Analyzer unavailable')}",
            "back": {
                "url": api.url(page=page, **found),
                "label": "All samples on hold",
            },
            "sample": accession,
            "cases": cases,
            "can_retry": any(c["reason"] != REJECTED for c in cases),
            "reasons": [
                {
                    "reason": reason,
                    "rows": list(group),
                    "select_url": api.url(**here, select=reason) + "#sample-tests",
                }
                for reason, group in groupby(cases, key=lambda r: r["reason"])
            ],
            "select": params.get("select", ""),
            "section_url": api.url(**here),
        }
    listing = api("standalone-clinical-samples", query={"page": page, "q": search})
    current = listing["page"]
    for s in listing["results"]:
        s["instrument"] = names.get(s["device_id"], "Analyzer unavailable")
        s["url"] = api.url(
            sample=s["accession"], machine=s["device_id"], page=current, **found
        )
    return {
        "listing": listing,
        "previous_url": api.url(page=current - 1, **found) if current > 1 else "",
        "next_url": api.url(page=current + 1, **found)
        if current < listing["pages"]
        else "",
        "search": search,
        "section_url": api.url(page=current, **found),
    }


def review_redirect(dashboard, api, params, message):
    back = {"page": params.get("page", 1)}
    if params.get("q"):
        back["q"] = params["q"][:255]
    if review_context(dashboard, api, params).get("cases"):
        back = {"sample": params["sample"], "machine": params["machine"], **back}
    return api.redirect(message, **back)


def batch_ids(values):
    ids = list(dict.fromkeys(identifier(v) for v in values))
    if not ids:
        raise ConsoleError(400, "Tick at least one test.")
    if len(ids) > BATCH_LIMIT:
        raise ConsoleError(400, f"Tick {BATCH_LIMIT} tests or fewer at a time.")
    return ids


def batch_context(api, values):
    cases = [case_context(api, i)["case"] for i in batch_ids(values)]
    batch = [c for c in cases if c["disposition"] == "review"]
    if not batch:
        raise ConsoleError(409, "Decisions for these results were already recorded.")
    return {"batch": batch}


def batch_decision(dashboard, api, params, posted):
    decision = posted.get("decision", "")
    if decision not in BATCH:
        raise ConsoleError(
            400, "Choose to dismiss or to document the laboratory amendment."
        )
    ids = batch_ids(posted.getlist("analyte_id"))
    digests = posted.getlist("preview")
    if len(digests) != len(ids):
        raise ConsoleError(400, "Preview the selected tests again.")
    codes = {
        str(pk): code
        for pk, code in clinical_rows(settings.LABCONNECT_FACILITY_ID)
        .filter(pk__in=ids)
        .values_list("pk", "code")
    }
    done, changed, stopped = 0, [], ""
    for analyte, digest in zip(ids, digests):
        try:
            api.post(
                "standalone-clinical-decision",
                analyte_id=analyte,
                data={
                    "action": decision,
                    "note": posted.get("note", ""),
                    "preview": digest,
                },
            )
            done += 1
        except ConsoleError as exc:
            if exc.status == 409:
                changed.append(codes.get(analyte, "a test"))
            elif not done:
                raise
            else:
                stopped = f" Stopped before the rest: {exc.detail}"
                break
    message = f"{done} {'result' if done == 1 else 'results'} {BATCH[decision]}."
    if changed:
        message += (
            f" Changed since the preview, so preview again: {', '.join(changed)}."
        )
    return review_redirect(dashboard, api, params, message + stopped)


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
    case["mapping_version"] = mapping_versions([case["mapping_id"]]).get(
        case["mapping_id"]
    )
    # A held result may point at a manual or signed native observation whose
    # report does not appear among the dashboard's successfully posted results.
    references = (
        clinical_rows(settings.LABCONNECT_FACILITY_ID)
        .filter(pk=case["id"])
        .values(
            "patient_id",
            "report_id",
            "assignment__service_request_id",
            "assignment__accession",
        )
        .first()
    )
    if references:
        case["accession"] = references["assignment__accession"]
        origin = care_origin()
        facility = identifier(settings.LABCONNECT_FACILITY_ID)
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
        raise ConsoleError(404, "This issue is no longer open.")
    if issue["code"] == "clinical_review" and issue["readable"]:
        raise ConsoleError(
            409, "Open Clinical review to record a decision about this result."
        )
    if issue["code"] == "clinical_review":
        issue = {**issue, "code": "unreadable"}
    return {
        "issue": issue,
        # Not from the dashboard: an open issue can outlive its recent assignment list.
        "uncertain_issue": Assignment.objects.filter(
            pk=issue["assignment_id"], status__in=UNCERTAIN
        ).exists(),
        "issue_instrument": bench_names(dashboard).get(
            str(issue["device_id"]), "Analyzer unavailable"
        ),
    }


def page_context(request, tab, dashboard, api):
    if tab == "clinical-review":
        context = review_context(dashboard, api, request.GET)
        if selected := request.GET.get("case"):
            context.update(case_context(api, selected))
        return context
    context = work_context(dashboard, api)
    if selected := request.GET.get("issue"):
        context.update(issue_context(dashboard, selected))
    return context


def find_tube(api, posted):
    tube = api.post(
        "standalone-clinical-tube", data={"accession": posted.get("accession", "")}
    )
    if expected := posted.get("specimen_id"):
        if str(tube["specimen_id"]) != identifier(expected):
            raise ConsoleError(
                409,
                "This barcode now points to a different sample. Scan the tube again.",
            )
    return tube


def routing_devices(dashboard):
    return [
        d
        for d in dashboard["devices"]
        if not d["paused"]
        and d["status"] != "draft"
        and d["automation"]["state"] != "revoked"
    ]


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
            409, "Choose an order from the same patient visit as the scanned tube."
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
        "routing_devices": routing_devices(dashboard),
    }


def action(request, tab, dashboard, api):
    posted = request.POST
    name = posted.get("action", "")
    if tab == "clinical-review":
        permission(dashboard, "review")
        if name == "case-preview":
            return {
                **review_context(dashboard, api, request.GET),
                **case_context(api, posted.get("analyte_id")),
            }
        if name == "case-decision":
            outcome = api.post(
                "standalone-clinical-decision",
                analyte_id=identifier(posted.get("analyte_id")),
                data={
                    "action": posted.get("decision", ""),
                    "note": posted.get("note", ""),
                    "preview": posted.get("preview", ""),
                },
            )
            return review_redirect(
                dashboard, api, request.GET, DECIDED[outcome["status"]]
            )
        if name == "sample-retry":
            try:
                outcome = api.post(
                    "standalone-clinical-sample-retry",
                    device_id=identifier(request.GET.get("machine")),
                    data={"accession": request.GET.get("sample", "")},
                )
            except ConsoleError as exc:
                if exc.status == 503:
                    exc.detail += (
                        " This sample’s results are kept, and Lab Connect will try "
                        "again by itself."
                    )
                raise
            return review_redirect(
                dashboard,
                api,
                request.GET,
                f"{outcome['posted']} sent to CARE, {outcome['held']} still on hold.",
            )
        if name == "batch-preview":
            return {
                **review_context(dashboard, api, request.GET),
                **batch_context(api, posted.getlist("selected")),
            }
        if name == "batch-decision":
            return batch_decision(dashboard, api, request.GET, posted)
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
                if data["device_id"] not in [
                    str(d["id"]) for d in routing_devices(dashboard)
                ]:
                    raise ConsoleError(409, "Choose an active analyzer.")
        api.post("standalone-clinical-association", kind=name, data=data)
        return api.redirect(
            {
                "aliases": "Short barcode approved.",
                "tube-links": "Order linked to this tube.",
                "routes": "Analyzer choice saved.",
            }[name]
        )
    if name == "provenance":
        report = identifier(posted.get("report"))
        rows = api("standalone-clinical-provenance", query={"report": report})
        versions = mapping_versions([r["mapping_id"] for r in rows])
        for row in rows:
            row["mapping_version"] = versions.get(row["mapping_id"])
            row["source_status"] = SOURCE_STATUS.get(
                row["source"].get("status"), row["source"].get("status", "")
            )
        return {
            **work_context(dashboard, api),
            "show_provenance": True,
            "provenance_rows": rows,
        }
    permission(dashboard, "review")
    if name == "resolve":
        issue = identifier(posted.get("issue_id"))
        issue_context(dashboard, issue)
        api.post(
            "lc-resolve",
            pk=issue,
            data={
                "reason": posted.get("reason", ""),
                "disposition": posted.get("disposition", "reviewed"),
            },
        )
        return api.redirect("Problem marked as done.")
    if name in {"prepare-rerun", "rerun"}:
        pk = identifier(posted.get("assignment_id"))
        context = work_context(dashboard, api)
        work = next((r for r in context["work_rows"] if str(r["id"]) == pk), None)
        if not work or not work["can_rerun"]:
            raise ConsoleError(
                409, "Refresh the worklist and check this sample's current status."
            )
        if name == "prepare-rerun":
            return {**context, "repeat_work": work}
        api.post("lc-rerun", pk=pk, data={"reason": posted.get("reason", "")})
        return api.redirect("A separate rerun was authorized.")
    raise ConsoleError(400, "Unknown worklist action.")
