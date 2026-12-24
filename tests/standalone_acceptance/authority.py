"""Recovery, pre-transmit cancellation, in-flight amendment and human-entered results via stock CARE."""

import json
import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

from simulators.reference import receive_push
from tests.standalone_acceptance import proxy
from tests.standalone_acceptance.client import check, wait
from tests.standalone_acceptance.seed import order as place_order


def worker(verb):
    # Operate only on the synthetic checkout-owned PID. The live bridge and edge stay online.
    if (
        os.environ.get("LABCONNECT_DEMO") != "true"
        or Path(os.environ["LC_DEMO_OWNER"]).resolve()
        != Path(os.environ["LC_STATE"]).resolve()
    ):
        raise RuntimeError("Worker restart requires the isolated demo installation")
    args = [sys.executable, "scripts/service.py", verb, "worker"]
    if verb == "start":
        args.extend(["--exec", sys.executable, "-m", "django", "labconnect_worker"])
    subprocess.run(args, check=True, timeout=20)


def new_order(bench, suffix):
    return place_order(bench.care, bench.site, "cbc", suffix + bench.run)


def order_url(bench, item):
    return bench.care.core + "service_request/" + item["service_request"] + "/"


def current(bench, item, state, timeout=75):
    return wait(
        lambda: bench.rows(
            "assignments",
            device_id=bench.devices["cbc"],
            accession=item["accession"],
            status=state,
        ),
        "Expected sampled order state " + state,
        timeout,
    )[0]


def restart_and_cancel(bench):
    issued = new_order(bench, "issued")
    check(
        bench.query(issued, "AUTHSENT")["status"] == "OK",
        "Fresh stock order did not reach native query",
    )
    original = current(bench, issued, "sent")
    worker("stop")
    try:
        queued = new_order(bench, "missedcreate")
        check(
            not bench.rows("assignments", accession=queued["accession"]),
            "Order was already projected while worker was stopped",
        )
        for state in ("on_hold", "active"):
            bench.care.request(
                "PUT",
                order_url(bench, issued),
                {"status": state, "locations": [bench.site["location"]]},
            )
    finally:
        worker("start")
    # No operator refresh or analyzer query for the newly created order. The worker
    # resumes its stored cursor and finds it through an authorized stock order list.
    discovered = current(bench, queued, "available", 150)
    changed = current(bench, issued, "reconciliation", 150)
    check(
        changed["id"] == original["id"]
        and changed["revision"] > original["revision"]
        and changed["delivery_id"] != original["delivery_id"],
        "Restored order was presented under the superseded delivery",
    )
    held = bench.query(issued, "RESTORED")
    check(
        not held["work"] and held["status"] == "AE",
        "Previously presented work was repeated after a missed authority change",
    )

    barrier = bench.relay.server
    barrier.before_confirm.clear()
    barrier.allow_confirm.clear()
    try:
        bench.post(f"assignments/{discovered['id']}/send/", {})
        check(
            barrier.before_confirm.wait(7),
            "The real edge did not reach pre-transmit confirmation",
        )
        current(bench, queued, "claimed", 3)
        bench.care.request(
            "POST",
            order_url(bench, queued) + "cancel/",
            {"status": "revoked"},
            expected=204,
        )
    finally:
        barrier.allow_confirm.set()
    bench.send_listener.settimeout(8)
    conn, _ = bench.send_listener.accept()
    with conn:
        conn.settimeout(6)
        check(
            conn.recv(1) == b"",
            "The analyzer received bytes after pre-send cancellation",
        )
    canceled = current(bench, queued, "canceled")
    check(
        canceled["revision"] > discovered["revision"],
        "Cancellation did not persist a new revision",
    )
    check(
        bench.query(queued, "CANCELED")["status"] == "NF",
        "Revoked order returned native work",
    )
    return {
        "worker_stopped_during_two_order_edits": True,
        "missed_create_discovered_by_restarted_worker": True,
        "restored_previously_sent": "reconciliation",
        "canceled_claim": "canceled",
        "native_bytes_after_cancellation": 0,
    }


def in_flight(bench):
    item = new_order(bench, "inflight")
    bench.refresh()
    before = current(bench, item, "available")
    bench.post(f"assignments/{before['id']}/send/", {})

    def change():
        bench.care.request(
            "PUT",
            order_url(bench, item),
            {"status": "on_hold", "locations": [bench.site["location"]]},
        )
        answer = bench.query(item, "INFLIGHT")
        check(
            not answer["work"] and answer["status"] == "NF",
            "Held order disclosed work after wire transmission",
        )

    wire = receive_push(bench.send_listener, before_ack=change)
    check(
        wire["message_id"] == f"{before['id']}.{before['revision']}",
        "Unexpected native order version",
    )
    after = current(bench, item, "reconciliation")
    check(
        after["id"] == before["id"] and after["revision"] > before["revision"],
        "Changed order did not supersede old transmission",
    )
    wait(
        lambda: bench.rows(
            "exceptions",
            assignment_id=before["id"],
            code="amended_after_presentation",
            open=True,
        ),
        "Missing in-flight clinical exception",
    )
    return {
        "native_order_received_before_edit": True,
        "original_native_ack": "AA",
        "superseded_assignment": "reconciliation",
        "amendment_visible": True,
    }


def held_receipt(bench, before):
    return wait(
        lambda: next(
            (
                r
                for r in bench.rows(
                    "receipts", device_id=bench.devices["cbc"], status="review"
                )
                if r["id"] not in before
            ),
            None,
        ),
        "Result was not held for clinical review",
        70,
    )


def manual_result(bench):
    item = new_order(bench, "manual")
    answer = bench.query(item, "MANUALREAD")
    check(answer["status"] == "OK", "Native query did not present the order")
    work = current(bench, item, "sent")
    url = "/api/v1/patient/" + bench.site["patient"] + "/diagnostic_report/"
    report = bench.care.post(
        url,
        {
            "status": "preliminary",
            "service_request": item["service_request"],
            "category": {
                "code": "LAB",
                "display": "Laboratory",
                "system": "http://terminology.hl7.org/CodeSystem/v2-0074",
            },
            "note": "Synthetic manual observation",
        },
    )
    definition = bench.site["definitions"]["WBC"]
    bench.care.post(
        url + report["id"] + "/upsert_observations/",
        {
            "observations": [
                {
                    "observation_definition": definition["slug"],
                    "observation": {
                        "status": "final",
                        "value_type": "quantity",
                        "value": {
                            "value": "7.17",
                            "unit": {
                                "code": "10*3/uL",
                                "display": "10*3/uL",
                                "system": "http://unitsofmeasure.org",
                            },
                        },
                        "note": "Entered by the synthetic laboratory operator",
                        "effective_datetime": datetime.now(UTC).isoformat(),
                    },
                }
            ]
        },
    )
    original = bench.reports(item)[0]["observations"][0]
    before = {r["id"] for r in bench.rows("receipts", device_id=bench.devices["cbc"])}
    check(
        bench.result(
            item,
            "MANUALMSG",
            "MANUALRUN",
            values={"WBC": "8.88"},
            work_id=work["id"],
            work_version=work["revision"],
        )["ack"]
        == "CA",
        "Lost custody of conflicting result",
    )
    receipt = held_receipt(bench, before)
    cases = bench.api.get(bench.api.lab + "clinical/cases/")
    case = next(
        c for c in cases if c["receipt_id"] == receipt["id"] and c["code"] == "WBC"
    )
    detail = bench.api.get(bench.api.lab + f"clinical/cases/{case['id']}/")
    check(
        detail["original_observation_id"] == original["id"]
        and detail["original_value"]["value"] == "7.17"
        and detail["source"]["value"] == "8.88"
        and not detail["can_reprocess"],
        "Manual review did not link the original and proposed measurements",
    )
    current_obs = bench.reports(item)[0]["observations"]
    check(
        current_obs == [original],
        "Source import altered the native human-entered observation",
    )
    other = bench.orders["chem"]
    prior = bench.reports(other)
    for target, name in [
        ({"accession": "LC-NO-SUCH-AUTH"}, "ABSENT"),
        (other, "DIFFTUBE"),
    ]:
        before = {
            r["id"] for r in bench.rows("receipts", device_id=bench.devices["cbc"])
        }
        check(
            bench.result(
                target,
                name + "MSG",
                name + "RUN",
                values={"WBC": "8.88"},
                work_id=work["id"],
                work_version=work["revision"],
            )["ack"]
            == "CA",
            "Incorrect custody response on mismatched tube",
        )
        held_receipt(bench, before)
    check(
        bench.reports(other) == prior
        and bench.reports(item)[0]["observations"] == [original],
        "Incorrect tube work was posted",
    )
    return {
        "native_operator_value": "7.17",
        "retained_proposed_value": "8.88",
        "manual_observations_after_processing": 1,
        "manual_entry_retained": True,
        "absent_and_mismatched_specimens_withheld": 2,
    }


def report_create_recovery(bench):
    item = new_order(bench, "reportack")
    check(bench.query(item, "REPORTREAD")["status"] == "OK", "New tube had no work")
    current(bench, item, "sent")
    proxy.arm("after_commit", target="report_create")
    try:
        check(
            bench.result(item, "REPORTMSG", "REPORTRUN", values={"WBC": "5.20"})["ack"]
            == "CA",
            "Report recovery receipt was not durable",
        )
        wait(proxy.FIRED.exists, "Report-create disconnect did not fire", 60)
        fault = json.loads(proxy.FIRED.read_text())
        check(
            fault["target"] == "report_create" and fault["upstream_status"] == 200,
            "Report creation not committed before connection loss",
        )
        report = bench.assert_values(item, {"WBC": "5.20"})
        check(
            bench.result(item, "REPORTMSG", "REPORTRUN", values={"WBC": "5.20"})["ack"]
            == "CA",
            "Source replay was not retained",
        )
        wait(
            lambda: any(
                r["status"] == "duplicate"
                for r in bench.rows("receipts", device_id=bench.devices["cbc"])[:1]
            ),
            "Report-create recovery replay was not classified",
        )
        reports = bench.reports(item)
        check(
            len(reports) == 1
            and reports[0]["id"] == report["id"]
            and len(reports[0]["observations"]) == 1,
            "Lost report response or replay duplicated native resources",
        )
        return {
            "report_create_after_commit": fault["upstream_status"],
            "reports_after_report_response_loss_and_replay": 1,
            "observations_after_report_response_loss_and_replay": 1,
        }
    finally:
        proxy.ARM.unlink(missing_ok=True)


def verify_authority(bench):
    return {
        **restart_and_cancel(bench),
        **in_flight(bench),
        **manual_result(bench),
        **report_create_recovery(bench),
    }
