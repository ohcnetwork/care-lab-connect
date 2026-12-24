"""Prove routine CARE ordering and reporting after the machines have been configured."""

import os
import select
from datetime import UTC, datetime

import django

from simulators.reference import CBC, CHEM, cbc_result, receive_push
from tests.standalone_acceptance.authority import worker
from tests.standalone_acceptance.client import check, wait
from tests.standalone_acceptance.seed import order


def verify_configured_workflow(bench):
    django.setup()
    from standalone.clinical_models import ScanCursor, SourceMessage
    from standalone.models import Assignment, Audit

    # Use the read-only demonstration ledger as a test observer. Any operator API
    # interaction, even a dashboard read, invalidates the hands-off journey.
    api_calls = []

    def observe(response, **kwargs):
        api_calls.append(response.request.method)

    bench.api.session.hooks["response"].append(observe)
    start = datetime.now(UTC)
    device_ids = bench.devices.values()
    check(
        os.environ.get("CARE_LOCATION_IDS") == bench.site["location"]
        and not os.environ.get("CARE_ENCOUNTER_IDS"),
        "This workflow needs the installer's normal location-only discovery scope",
    )

    def stock_order(profile, activity, label):
        return order(
            bench.care, bench.site, profile, label + bench.run, activity_key=activity
        )

    def assignment(item, device):
        rows = Assignment.objects.filter(
            service_request_id=item["service_request"], parent=None
        )
        identities = list(rows.values_list("device_id", flat=True))
        if not identities:
            return False
        check(
            [str(pk) for pk in identities] == [bench.devices[device]],
            "A stock order routed to the wrong machine",
        )
        return rows.get()

    def automatic_delivery(item, suffix):
        # Wait for an unsolicited connection from the real Go process. Waiting here
        # does not contact the gateway or service, or cause an assignment to be made.
        check(
            select.select([bench.auto_listener], [], [], 120)[0],
            "No automatic native push arrived",
        )
        wire = receive_push(bench.auto_listener)
        work = wire["work"][0]
        check(
            wire["accession"] == item["accession"]
            and sorted(x["order_code"] for x in wire["work"]) == sorted(CBC),
            "Pushed wire order contained the wrong tube or observation set",
        )
        assigned = assignment(item, "cbc_auto")
        check(
            assigned
            and assigned.mode == "push"
            and str(assigned.pk) == work["work_id"]
            and assigned.revision == work["version"],
            "Pushed order did not match the worker assignment",
        )
        result = cbc_result(
            "127.0.0.1",
            bench.auto_scan_port,
            item["accession"],
            "AUTO-M" + suffix,
            "AUTO-R" + suffix,
            work_id=work["work_id"],
            work_version=work["version"],
        )
        check(
            result["ack"] == "CA", "Automatic CBC did not accept native result custody"
        )
        return bench.assert_values(item, CBC)

    try:
        worker("stop")
        try:
            scan = stock_order("cbc", "cbc", "cfscan")
            auto = stock_order("cbc", "cbc_auto", "cfauto")
            chem = stock_order("chem", "chem", "cfchem")
            other = stock_order("cbc", "cbc_unrouted", "cfother")
            out_of_scope = order(
                bench.care, bench.site, "cbc", "cfoffsite" + bench.run, locations=[]
            )
            check(
                not Assignment.objects.filter(
                    service_request_id__in=[
                        it["service_request"]
                        for it in (scan, auto, chem, other, out_of_scope)
                    ]
                ).exists(),
                "An order was projected before the worker restarted",
            )
        finally:
            worker("start")
        first = automatic_delivery(auto, "1")
        wait(
            lambda: assignment(scan, "cbc"),
            "Worker did not independently route stock order",
            120,
        )
        # Identical tube and assays cannot override the selected activity.
        for number, item in enumerate((auto, other, out_of_scope)):
            negative = bench.query(item, f"INELIGIBLE-{number}")
            check(
                negative["status"] == "NF" and not negative["work"],
                "Unselected activity produced query work",
            )
        query = bench.query(scan, "CONFIGREAD")
        check(
            query["status"] == "OK"
            and sorted(x["order_code"] for x in query["work"]) == sorted(CBC),
            "Correct scan did not return the selected stock panel",
        )
        work = query["work"][0]
        check(
            bench.result(
                scan,
                "CFS-M",
                "CFS-R",
                work_id=work["work_id"],
                work_version=work["version"],
            )["ack"]
            == "CA",
            "Native scan result was rejected",
        )
        scan_report = bench.assert_values(scan, CBC)
        frames = bench.serial(chem, "CFC-M", "CFC-R")["frames_acked"]
        check(
            frames > 1, "Results-only chemistry did not accept the serial transmission"
        )
        chem_report = bench.assert_values(chem, CHEM)
        # Submit another stock order after the first sweep. Its delivery proves a
        # recurring poll, not just an initial scan on service startup.
        second = stock_order("cbc", "cbc_auto", "cfnext")
        second_report = automatic_delivery(second, "2")

        unexpected = bench.result(
            other, "CFOTHER-M", "CFOTHER-R", values={"HGB": "14.00"}
        )
        check(unexpected["ack"] == "CA", "Ineligible sample lost byte custody")
        wait(
            lambda: SourceMessage.objects.filter(
                device_id=bench.devices["cbc"],
                message_id="CFOTHER-M",
                first_receipt__status__in=["review", "withheld"],
            ).exists(),
            "Unselected result did not reach review",
            65,
        )
        # A results-only machine has no order sweep; its results match on arrival.
        worklist_ids = [bench.devices["cbc"], bench.devices["cbc_auto"]]
        wait(
            lambda: ScanCursor.objects.filter(
                device_id__in=worklist_ids, completed_at__gt=start
            ).count()
            == len(worklist_ids),
            "Not all machines completed a discovery sweep",
            150,
        )
        check(
            not Assignment.objects.filter(
                service_request_id=other["service_request"]
            ).exists()
            and not bench.reports(other),
            "Unselected activity acquired clinical work or a diagnostic report",
        )

        check(
            not Assignment.objects.filter(
                service_request_id=out_of_scope["service_request"]
            ).exists()
            and not bench.reports(out_of_scope),
            "Location-excluded order received work or a report",
        )
        path = (
            f"/api/v1/patient/{bench.site['patient']}/diagnostic_report/{first['id']}/"
        )
        bench.care.request(
            "PUT", path, {"status": "final", "category": first["category"]}
        )
        verified = bench.assert_values(auto, CBC, report_status="final")
        check(
            verified["id"] == first["id"]
            and verified["updated_by"]["id"] == bench.site["user"],
            "Final stock report was not verified by the named human clinician",
        )
        check(
            not api_calls
            and not Audit.objects.filter(
                device_id__in=device_ids, actor__isnull=False, created_at__gte=start
            ).exists(),
            "A Lab Connect operator acted during routine testing",
        )
        return {
            "stock_orders_after_configuration": 6,
            "machines": 3,
            "orders_placed_while_worker_stopped": 5,
            "discovery_scope": "stock CARE location only",
            "out_of_scope_order": {
                "native_query": "NF",
                "assignments": 0,
                "reports": 0,
            },
            "automatic_native_pushes": 2,
            "native_barcode_query": "OK",
            "native_chemistry_frames": frames,
            "same_assays_unselected_activity": {
                "native_query": "NF",
                "assignments": 0,
                "reports": 0,
                "unsolicited_reading_held": True,
            },
            "preliminary_reports": 4,
            "preliminary_observations": sum(
                len(r["observations"])
                for r in (first, scan_report, chem_report, second_report)
            ),
            "clinician_verified_stock_report": verified["status"],
            "operator_http_requests": len(api_calls),
            "machines_with_completed_discovery_sweep": len(worklist_ids),
        }
    finally:
        bench.api.session.hooks["response"].remove(observe)
