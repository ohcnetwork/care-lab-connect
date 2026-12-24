"""Interactive synthetic instrument cycles using the running standalone verification bench."""

import select
from decimal import Decimal
from uuid import uuid4

from simulators.reference import CBC, CHEM, cbc_result, receive_push
from tests.standalone_acceptance.seed import order


def _report(bench, tube, expected):
    report = bench.assert_values(tube, expected)
    print(f"CARE DiagnosticReport {report['id']} — {report['status']}")
    for obs in report["observations"]:
        definition = obs["observation_definition"]
        label = definition.get("title") or definition.get("slug") or definition["id"]
        value = obs["value"]
        print(f"  {label}  {Decimal(str(value['value']))} {value['unit']['code']}")
    return {
        "report_status": report["status"],
        "observation_count": len(report["observations"]),
    }


def _cbc(bench, tube, mode, label, fresh):
    if mode == "push":
        print("Waiting for the analyzer to receive its order from CARE…", flush=True)
        if not select.select([bench.auto_listener], [], [], 120)[0]:
            raise AssertionError("The gateway did not deliver the automatic CBC order")
        answer = receive_push(bench.auto_listener)
        if answer["accession"] != tube["accession"]:
            raise AssertionError("Push was addressed to a different tube")
        result_port = bench.auto_scan_port
        delivery = {"automatic_native_push": True}
        print("Analyzer accepted the automatically delivered order.")
    else:
        answer = bench.query(tube, f"Q-{label}")
        if answer["status"] != "OK":
            if fresh:
                raise AssertionError(f"Fresh CARE order returned {answer['status']}")
            print(f"Reference analyzer returned {answer['status']}. No sample run.")
            return {"worklist_status": answer["status"], "order_codes": []}
        result_port = bench.scan_port
        delivery = {"worklist_status": answer["status"]}
    work = answer["work"]
    codes = [row["order_code"] for row in work]
    if sorted(codes) != sorted(CBC):
        raise AssertionError("Native worklist differs from the synthetic CBC panel")
    identities = {(row["work_id"], row["version"]) for row in work}
    if len(identities) != 1:
        raise AssertionError("Expected one ordered synthetic CBC panel")
    work_id, version = identities.pop()
    print("Analyzer worklist:", ", ".join(codes))
    reply = cbc_result(
        bench.auto_listener.getsockname()[0],
        result_port,
        tube["accession"],
        f"M-{label}",
        f"R-{label}",
        work_id=work_id,
        work_version=version,
    )
    if reply["ack"] != "CA":
        raise AssertionError("Gateway declined result custody")
    return {
        **delivery,
        "order_codes": codes,
        "result_custody": reply["ack"],
        **_report(bench, tube, CBC),
    }


def _prompt(bench):
    print(
        "Synthetic reference bench. Enter scan, push, chemistry, label, "
        "scan LABEL or quit.",
        flush=True,
    )
    labels: dict[str, dict] = {}
    actions = []
    while True:
        try:
            args = input("lab> ").split()
        except EOFError:
            break
        if not args:
            continue
        if len(args) == 1 and args[0] in labels:
            args = ["scan", args[0]]
        action = args[0].lower()
        if action in {"quit", "exit"}:
            break
        if action not in {"label", "scan", "push", "chemistry"} or (
            len(args) != 1 and (action != "scan" or len(args) != 2)
        ):
            print("Enter scan, push, chemistry, label, scan LABEL or quit.")
            continue
        label = uuid4().hex[:12]
        fresh = len(args) == 1
        if not fresh:
            tube = labels.get(args[1])
            if tube is None:
                reply = bench.query({"accession": args[1]}, f"Q-{label}")
                print(
                    "Barcode lookup:",
                    reply["status"],
                    ", ".join(row["order_code"] for row in reply["work"]),
                )
                actions.append(
                    {
                        "action": "lookup",
                        "worklist_status": reply["status"],
                        "worklist_count": len(reply["work"]),
                    }
                )
                continue
        else:
            panel = "chem" if action == "chemistry" else "cbc"
            activity = "cbc_auto" if action == "push" else panel
            tube = order(bench.care, bench.site, panel, label, activity_key=activity)
            labels[tube["accession"]] = tube
        print(f"Synthetic tube {tube['accession']}")
        if action == "label":
            print("Scan or enter the printed barcode at the prompt.")
            actions.append({"action": "label"})
            continue
        if action == "chemistry":
            result = bench.serial(tube, f"M-{label}", f"R-{label}")
            if result["frames_acked"] < 1:
                raise AssertionError("Serial result custody was not acknowledged")
            print(f"Chemistry analyzer delivered {result['frames_acked']} ASTM frames.")
            row = {"frames_acked": result["frames_acked"], **_report(bench, tube, CHEM)}
        else:
            row = _cbc(bench, tube, action, label, fresh)
        actions.append({"action": action, **row})
    return actions


def run(bench):
    operator_requests = 0

    def count_operator_request(response, **kwargs):
        nonlocal operator_requests
        operator_requests += 1

    hooks = bench.api.session.hooks["response"]
    hooks.append(count_operator_request)
    try:
        actions = _prompt(bench)
    finally:
        hooks.remove(count_operator_request)
    if operator_requests:
        raise AssertionError("Routine commands contacted the Lab Connect operator API")
    return {"actions": actions, "operator_http_requests": operator_requests}
