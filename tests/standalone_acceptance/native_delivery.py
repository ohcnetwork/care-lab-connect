"""Exercise unknown instrument delivery and a separately authorized physical rerun."""

from uuid import uuid4

from simulators.reference import CBC, receive_push
from tests.standalone_acceptance.client import check, wait
from tests.standalone_acceptance.transport import listener_ready


def verify_lost_ack(bench):
    tag = uuid4().hex[:8]
    item = bench.order("cbc", f"nack{tag}")
    original = bench.status(item, "available")
    # The independent peer accepts the complete order, returns no ACK and closes.
    lost = bench.push(item, ack=None)
    original_rows = bench.rows("assignments", id=original["id"], status="unknown")
    check(len(original_rows) == 1, "Missing unknown outcome for the original work")
    check(
        original_rows[0]["delivery_id"] == original["delivery_id"],
        "Unknown outcome changed the original delivery identity",
    )
    check(not bench.reports(item), "An unknown transmission created a clinical result")
    bench.api.request(
        "POST",
        bench.api.lab + f"assignments/{original['id']}/rerun/",
        {"reason": "Synthetic attempt before bench reconciliation"},
        expected=409,
    )
    bench.edge.stop(crash=True)
    bench.edge.start()
    wait(
        lambda: listener_ready(bench.scan_port, bench.edge),
        "Gateway failed to resume its native receivers",
    )
    check(
        bool(bench.rows("assignments", id=original["id"], status="unknown")),
        "Restart lost the unresolved push",
    )
    old_timeout = bench.send_listener.gettimeout()
    silent_window = 2
    bench.send_listener.settimeout(silent_window)
    try:
        try:
            connection, _ = bench.send_listener.accept()
        except TimeoutError:
            pass
        else:
            connection.close()
            raise AssertionError(
                "Agent reconnected to the analyzer for unresolved work"
            )
    finally:
        bench.send_listener.settimeout(old_timeout)

    issues = wait(
        lambda: bench.rows("exceptions", assignment_id=original["id"], open=True),
        "Missing operator case for uncertain analyzer delivery",
    )
    cleared = bench.post(
        f"exceptions/{issues[0]['id']}/resolve/",
        {
            "reason": "Synthetic analyzer confirmed this tube was not run",
            "disposition": "not_run",
        },
    )
    check(not cleared["open"], "Lab lead disposition did not close the exception")
    parent = bench.status(item, "reconciled")
    check(parent["id"] == original["id"], "Reconciliation affected unrelated work")
    repeat = bench.post(
        f"assignments/{original['id']}/rerun/",
        {
            "reason": "Synthetic lab lead approved a repeat after checking the instrument"
        },
    )
    native = receive_push(bench.send_listener)
    acknowledged = bench.status(item, "acknowledged")
    check(
        acknowledged["id"] == repeat["id"] != original["id"]
        and acknowledged["delivery_id"] != original["delivery_id"]
        and native["message_id"] != lost["message_id"]
        and native["accession"] == item["accession"]
        and sorted(row["order_code"] for row in native["work"]) == sorted(CBC)
        and {(row["work_id"], row["version"]) for row in native["work"]}
        == {(repeat["id"], acknowledged["revision"])},
        "Repeat does not carry a distinct delivery and the exact ordered work",
    )
    custody = bench.result(
        item,
        f"REPEAT-M-{tag}",
        f"REPEAT-R-{tag}",
        work_id=repeat["id"],
        work_version=acknowledged["revision"],
    )
    check(custody["ack"] == "CA", "Gateway declined the authorized rerun result")
    report = bench.assert_values(item, CBC)
    check(
        bench.status(item, "completed")["id"] == repeat["id"],
        "Completed result did not belong to the authorized repeat",
    )
    check(
        bool(bench.rows("assignments", id=original["id"], status="reconciled")),
        "Original unknown run was overwritten",
    )
    return {
        "original_native_ack": "absent",
        "unknown_outcome_preserved": True,
        "unresolved_rerun_http": 409,
        "gateway_restarted_before_reconciliation": True,
        "no_retransmit_window_seconds": silent_window,
        "human_disposition": "not_run",
        "rerun_delivery_identity": "distinct",
        "rerun_native_ack": "AA",
        "preliminary_observations": len(report["observations"]),
        "care_release_state": report["status"],
    }
