"""Exercise the standalone bridge, independent analyzer simulators and unmodified stock CARE."""

import argparse
import contextlib
import importlib.util
import json
import os
import platform
import pty
import secrets
import socket
import statistics
import tempfile
import time
import tty
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import uuid4

from deploy.demo.terminology import ASSAYS, PANELS
from simulators.reference import (
    CBC,
    CHEM,
    ExchangeError,
    cbc_query,
    cbc_result,
    chem_result,
    receive_push,
)
from tests.standalone_acceptance import proxy
from tests.standalone_acceptance.client import (
    ROOT,
    STATE,
    Operator,
    Stock,
    check,
    load,
    private_json,
    private_text,
    wait,
)
from tests.standalone_acceptance.recovery import verify_recovery
from tests.standalone_acceptance.seed import order as place_order
from tests.standalone_acceptance.transport import (
    Agent,
    Relay,
    free_port,
    listener_ready,
)

HOST = "127.0.0.1"
CBC_PROFILE = "cbc-hl7-v1"
CHEM_PROFILE = "chem-astm-v1"
OUTPUT = ROOT / "evidence" / "standalone-acceptance.json"


class Bench:
    def __init__(self, stack, folder):
        self.resources = stack
        self.folder = folder
        self.site = load("seed.json")
        self.care = Stock(load("care-actor.json"))
        self.api = Operator(load("operator.json"))
        self.facility_id = self.site["facility_id"]
        check(
            self.facility_id == self.api.facility == self.care.facility,
            "Synthetic fixture and operator refer to different facilities",
        )
        self.run = secrets.token_hex(3)
        self.devices = {}
        self.orders = self.site["orders"]

    def snapshot(self):
        return self.api.get(self.api.lab + "dashboard/")

    def rows(self, key, **fields):
        return [
            r
            for r in self.snapshot()[key]
            if all(r.get(k) == v for k, v in fields.items())
        ]

    def post(self, path, body):
        return self.api.post(self.api.lab + path, body)

    def refresh(self):
        return self.post("refresh/", {})

    def order(self, panel, label):
        item = place_order(self.care, self.site, panel, label + self.run)
        self.refresh()
        return item

    def isolate(self):
        import psycopg
        from psycopg.conninfo import conninfo_to_dict

        check(
            importlib.util.find_spec("care") is None,
            "Standalone qualification interpreter can import the CARE ORM",
        )
        check(
            "DATABASE_URL" not in os.environ,
            "Standalone runtime inherited a stock CARE DB credential",
        )
        app_db = os.environ["LABCONNECT_DATABASE_URL"]
        with psycopg.connect(app_db) as conn:
            names = conn.execute(
                "select current_database(),current_user,to_regclass('emr_specimen')"
            ).fetchone()
        check(
            names is not None and names[2] is None,
            "Standalone DB contains CARE clinical tables",
        )
        foreign = {
            **conninfo_to_dict(app_db),
            "dbname": "care",
            "port": 55441,
            "connect_timeout": 2,
        }
        try:
            conn = psycopg.connect(**foreign)
        except psycopg.OperationalError as exc:
            check(
                "authentication failed" in str(exc) or "does not exist" in str(exc),
                "Unable to establish independent PostgreSQL credential denial",
            )
        else:
            conn.close()
            raise AssertionError(
                "Standalone DB role connected to the stock CARE database"
            )
        schema = self.care.session.get(self.care.url + "/api/schema/", timeout=30)
        check(
            schema.status_code == 200
            and "diagnostic_report" in schema.text
            and "/api/labconnect/" not in schema.text,
            "Stock CARE OpenAPI should expose native clinical routes only",
        )
        mounted = self.care.session.get(
            self.care.url + self.api.lab + "dashboard/", timeout=15
        )
        check(
            mounted.status_code == 404,
            "Stock CARE mounted a standalone application route",
        )
        unauth = self.api.session.get(
            self.api.url
            + self.api.lab.replace(self.facility_id, str(uuid4()))
            + "dashboard/",
            timeout=10,
        )
        check(
            unauth.status_code in (403, 404),
            "Local identity crossed its facility scope",
        )
        scoped = Stock(
            {
                "username": os.environ["CARE_SERVICE_USERNAME"],
                "password": Path(os.environ["CARE_SERVICE_PASSWORD_FILE"])
                .read_text()
                .strip(),
                "facility_id": self.facility_id,
            }
        )
        principal = scoped.get("/api/v1/users/getcurrentuser/")
        check(
            principal["id"] == self.site["service_account_id"]
            and principal["is_service_account"]
            and not principal["is_superuser"]
            and [facility["id"] for facility in principal["facilities"]]
            == [self.facility_id],
            "The integration principal must be a non-superuser service account in exactly one facility",
        )
        unfiltered = scoped.session.get(
            scoped.url + scoped.core + "service_request/", timeout=10
        )
        check(
            unfiltered.status_code == 400,
            "Stock unfiltered order discovery unexpectedly succeeded",
        )
        scoped_orders = scoped.get(
            scoped.core + "service_request/?location=" + self.site["location"]
        )
        check(
            scoped_orders["count"] >= 3,
            "Scoped service discovery missed the seeded location orders",
        )
        return {
            "stock_schema_http": schema.status_code,
            "plugin_route_http": mounted.status_code,
            "stock_schema_contains_bridge": False,
            "foreign_operator_route": unauth.status_code,
            "app_role_can_connect_stock_db": False,
            "care_orm_available": False,
            "unfiltered_order_list": unfiltered.status_code,
            "facility_scoped_service_account": True,
            "scoped_location_orders": scoped_orders["count"],
        }

    def initialize(self, *, interactive=False):
        # Only supersede fixtures previously installed by this exact synthetic harness.
        snapshot = self.snapshot()
        prior = [
            g
            for g in snapshot["gateways"]
            if g["name"].startswith("Standalone acceptance ")
        ]
        for gate in prior:
            linked = [d for d in snapshot["devices"] if d["gateway_id"] == gate["id"]]
            if not all(d["name"].startswith("Standalone acceptance ") for d in linked):
                continue
            if not gate.get("revoked"):
                self.post(f"gateways/{gate['id']}/revoke/", {})
            # Retired test machines continue to own their configured activities
            # until an operator explicitly transfers them. Preserve the history.
            for device in linked:
                if device.get("activities"):
                    base = f"devices/{device['id']}/activities/"
                    preview = self.post(base + "preview/", {"activities": []})
                    self.post(
                        base,
                        {
                            "activities": [],
                            "preview_token": preview["preview_token"],
                            "expected_revision": preview["expected_revision"],
                        },
                    )
        if not interactive and (
            prior or any(self.reports(item) for item in self.orders.values())
        ):
            self.orders = {
                k: place_order(self.care, self.site, p, k + self.run)
                for k, p in (("scan", "cbc"), ("send", "cbc"), ("chem", "chem"))
            }
            self.site["orders"] = self.orders
            private_json(STATE / "seed.json", self.site)
        self.master, slave = pty.openpty()
        for fd in (self.master, slave):
            self.resources.callback(os.close, fd)
        tty.setraw(slave)
        self.scan_port = free_port()
        self.auto_scan_port = free_port()
        self.auto_listener = self.resources.enter_context(
            socket.create_server((HOST, 0))
        )
        self.auto_listener.settimeout(90)
        self.send_listener = self.resources.enter_context(
            socket.create_server((HOST, 0))
        )
        self.send_listener.settimeout(25)
        self.relay = Relay(self.folder, backend_url=self.api.url)
        self.resources.callback(self.relay.close)
        gate = self.post("enroll/", {"name": "Standalone acceptance " + self.run})
        for name, profile, mode, caps, conn in [
            (
                "cbc",
                CBC_PROFILE,
                "query",
                ["query", "push", "results"],
                {
                    "transport": "mllp",
                    "listen": f"{HOST}:{self.scan_port}",
                    "peer_ip": HOST,
                    "push_address": f"{HOST}:{self.send_listener.getsockname()[1]}",
                },
            ),
            (
                "cbc_auto",
                CBC_PROFILE,
                "push",
                ["push", "results"],
                {
                    "transport": "mllp",
                    "listen": f"{HOST}:{self.auto_scan_port}",
                    "peer_ip": HOST,
                    "push_address": f"{HOST}:{self.auto_listener.getsockname()[1]}",
                },
            ),
            (
                "chem",
                CHEM_PROFILE,
                "results",
                ["results"],
                {"transport": "astm-serial", "port": os.ttyname(slave), "baud": 9600},
            ),
        ]:
            obj = self.post(
                "devices/",
                {
                    "gateway_id": gate["gateway_id"],
                    "name": "Standalone acceptance " + name.upper() + " " + self.run,
                    "profile": profile,
                    "mode": mode,
                    "capabilities": caps,
                    "connection": conn,
                },
            )
            self.devices[name] = obj["id"]
        self.edge = Agent(self.folder, self.relay, gate["credential"])

        def close_gateway():
            self.edge.close()
            private_text(
                STATE / "gateway.log",
                (self.folder / "agent.log").read_text(errors="replace"),
            )

        self.resources.callback(close_gateway)
        self.edge.start()
        wait(
            lambda: listener_ready(self.scan_port, self.edge)
            and listener_ready(self.auto_scan_port, self.edge),
            "Native MLLP listener did not start",
        )
        reused = self.api.session.post(
            self.api.url + "/api/labconnect/v1/edge/enroll/",
            json={"credential": gate["credential"]},
            timeout=10,
        )
        check(reused.status_code in (401, 403), "Reused gateway enrollment credential")
        return {
            "native_process": True,
            "enrollment_reuse_http": reused.status_code,
            "device_count": len(self.devices),
        }

    def query(self, item, tag):
        return cbc_query(HOST, self.scan_port, item["accession"], tag)

    def result(self, item, message, run_id, **kwargs):
        return cbc_result(
            HOST, self.scan_port, item["accession"], message, run_id, **kwargs
        )

    def serial(self, item, message, run_id, **kwargs):
        return chem_result(self.master, item["accession"], message, run_id, **kwargs)

    def status(self, item, status):
        rows = wait(
            lambda: self.rows(
                "assignments", accession=item["accession"], status=status
            ),
            "Expected assignment " + status,
            50,
        )
        return rows[0]

    def push(self, item, ack="AA"):
        work = self.status(item, "available")
        self.post(f"assignments/{work['id']}/send/", {})
        wire = receive_push(self.send_listener, ack=ack)
        check(
            wire["message_id"] == f"{work['id']}.{work['revision']}"
            and wire["accession"] == item["accession"],
            "Pushed wire identity differs from authorized work",
        )
        self.status(item, "acknowledged" if ack == "AA" else "unknown")
        return wire

    def commission(self):
        tube = {"accession": "LCCOMMISSION" + self.run}
        check(
            self.result(tube, "SETUP-CBC", "SETUP-CBC")["ack"] == "CA",
            "No durable CBC commissioning ACK",
        )
        check(
            self.serial(tube, "SETUP-CHEM", "SETUP-CHEM")["frames_acked"] > 0,
            "No serial commissioning ACK",
        )
        check(
            cbc_result(
                HOST, self.auto_scan_port, tube["accession"], "SETUP-AUTO", "SETUP-AUTO"
            )["ack"]
            == "CA",
            "Automatic CBC machine did not accept custody of its commissioning message",
        )
        count = 0
        self.site["setup_devices"] = {}
        for n, panel in (("cbc", "cbc"), ("cbc_auto", "cbc"), ("chem", "chem")):
            device = self.devices[n]
            receipt = wait(
                lambda: self.rows("receipts", device_id=device, status="commissioning"),
                "No commissioning receipt in app",
            )[0]
            self.post(
                f"devices/{device}/commission/",
                {
                    "barcode": tube["accession"],
                    "receipt_id": receipt["id"],
                    "connection_ok": True,
                },
            )
            panel_slug = self.site["panels"][n]
            stock = self.care.get(
                self.care.core + "activity_definition/" + panel_slug + "/"
            )
            choices = {"activities": [{"id": stock["id"], "slug": panel_slug}]}
            base = f"devices/{device}/activities/"
            preview = self.post(base + "preview/", choices)
            check(
                not preview["blockers"],
                f"Native catalogue preview had blockers: {preview['blockers']}",
            )
            expected_kind, codes = PANELS[panel]
            activity = preview["activities"][0]
            check(
                {r["source_code"] for r in activity["observations"]} == set(codes)
                and {r["type"] for r in activity["specimens"]} == {expected_kind},
                "Selection did not resolve its expected linked stock definitions",
            )
            response = self.post(
                base,
                {
                    **choices,
                    "expected_revision": preview["expected_revision"],
                    "preview_token": preview["preview_token"],
                },
            )
            check(response["activity_revision"] == 1, "Initial approval was not saved")
            self.site["setup_devices"][n] = {
                "id": device,
                "activity_id": stock["id"],
                "activity_slug": panel_slug,
            }
            count += len(codes) * (1 if n == "chem" else 2)
            self.post(f"devices/{device}/activate/", {"level": "simulated"})
        private_json(STATE / "seed.json", self.site)

        def ready():
            try:
                return self.query({"accession": "LCUNKNOWN"}, "READY")["status"] == "NF"
            except (ConnectionError, ExchangeError):
                return False

        wait(ready, "Activated configuration did not reach gateway")
        return {
            "commissioning_receipts": 3,
            "stock_activity_definitions_selected": 3,
            "approved_mappings": count,
            "hardware_qualification": "simulated",
        }

    def reports(self, item):
        p = f"/api/v1/patient/{self.site['patient']}/diagnostic_report/"
        return [
            self.care.get(p + r["id"] + "/")
            for r in self.care.get(p + "?service_request=" + item["service_request"])[
                "results"
            ]
        ]

    def assert_values(self, item, expected, report_status="preliminary"):
        def read():
            reports = self.reports(item)
            if not reports or len(reports[0]["observations"]) < len(expected):
                return False
            check(
                len(reports) == 1 and reports[0]["status"] == report_status,
                "Unexpected CARE report count or status",
            )
            obs = reports[0]["observations"]
            observed = {
                o["observation_definition"]["id"]: (
                    Decimal(o["value"]["value"]),
                    o["value"]["unit"]["code"],
                )
                for o in obs
            }
            desired = {
                self.site["definitions"][k]["id"]: (Decimal(v), ASSAYS[k][2])
                for k, v in expected.items()
            }
            check(
                len(obs) == len(observed) and observed == desired,
                "CARE observation identities, quantities, or units differ",
            )
            check(
                all(
                    o.get("created_by", {}).get("id") == self.site["service_account_id"]
                    for o in obs
                ),
                "CARE observations not attributed to integration service account",
            )
            return reports[0]

        return wait(read, "Expected observations did not appear in stock CARE", 75)

    def query_and_result(self):
        scan = self.orders["scan"]
        elapsed = []
        for i in range(5):
            start = time.monotonic()
            answer = self.query(scan, f"READ-{i}")
            elapsed.append((time.monotonic() - start) * 1000)
            check(
                answer["status"] == "OK"
                and sorted(w["order_code"] for w in answer["work"]) == sorted(CBC),
                f"Native scan {i + 1} returned {answer['status']} and {len(answer['work'])} rows",
            )
            check(max(elapsed) < 5000, "Native query exceeded profile deadline")
            self.status(scan, "sent")
        for i, accession in enumerate(
            ["LC-UNKNOWN", scan["accession"][:-1], self.orders["chem"]["accession"]]
        ):
            response = self.query({"accession": accession}, f"EMPTY-{i}")
            check(
                response["status"] == "NF" and not response["work"],
                "Ineligible tube returned work",
            )
        check(
            self.result(scan, "FIRST", "CBC-R", values={"WBC": CBC["WBC"]})["ack"]
            == "CA",
            "Partial result rejected",
        )
        partial = self.assert_values(scan, {"WBC": CBC["WBC"]})
        check(
            self.result(
                scan,
                "LATE",
                "CBC-R",
                values={k: v for k, v in CBC.items() if k != "WBC"},
            )["ack"]
            == "CA",
            "Late result rejected",
        )
        complete = self.assert_values(scan, CBC)
        check(partial["id"] == complete["id"], "Late result created a second report")
        self.status(scan, "completed")
        return {
            "samples": len(elapsed),
            "median_ms": round(statistics.median(elapsed), 2),
            "max_ms": round(max(elapsed), 2),
            "report_status": complete["status"],
            "observations": 3,
        }

    def push_and_result(self):
        item = self.orders["send"]
        wire = self.push(item)
        check(
            sorted(w["order_code"] for w in wire["work"]) == sorted(CBC),
            "Native pushed codes differ from ordered assays",
        )
        w = wire["work"][0]
        check(
            self.result(
                item,
                "PUSH-M",
                "PUSH-R",
                work_id=w["work_id"],
                work_version=w["version"],
            )["ack"]
            == "CA",
            "Push result rejected",
        )
        self.assert_values(item, CBC)
        self.status(item, "completed")
        return {
            "native_ack": "AA",
            "reported_analytes": 3,
            "care_release_state": "preliminary",
        }

    def chemistry(self):
        item = self.orders["chem"]
        ack = self.serial(item, "CHEM-M", "CHEM-R")
        self.assert_values(item, CHEM)
        check(ack["frames_acked"] > 1, "Expected multiple serial frames")
        return {
            "pty_frames": ack["frames_acked"],
            "reported_analytes": 2,
            "order_transmitted": False,
        }

    def final_report(self):
        scan = self.orders["scan"]
        report = self.assert_values(scan, CBC)
        detail = (
            f"/api/v1/patient/{self.site['patient']}/diagnostic_report/{report['id']}/"
        )
        self.care.request(
            "PUT", detail, {"status": "final", "category": report["category"]}
        )
        before = {r["id"] for r in self.rows("receipts", device_id=self.devices["cbc"])}
        check(
            self.result(scan, "CORRECT", "CBC-R", values={"WBC": "6.50"}, status="C")[
                "ack"
            ]
            == "CA",
            "Correction lost custody",
        )
        wait(
            lambda: any(
                r["id"] not in before and r["status"] in {"review", "withheld"}
                for r in self.rows("receipts", device_id=self.devices["cbc"])
            ),
            "Final correction was not held",
            50,
        )
        after = self.assert_values(scan, CBC, report_status="final")
        return {
            "original_observations": len(report["observations"]),
            "unchanged_signed_observations": len(after["observations"]),
        }

    def uncertain(self, mode):
        item = self.order("cbc", mode.replace("_", ""))
        check(
            self.query(item, "FAULTREAD")["status"] == "OK",
            "No ordered work for response-loss test",
        )
        old = {r["id"] for r in self.rows("receipts", device_id=self.devices["cbc"])}
        proxy.arm(mode)
        try:
            check(
                self.result(
                    item, "FAULT-" + mode, "RUN-" + mode, values={"WBC": "5.20"}
                )["ack"]
                == "CA",
                "Result failed before upstream transport",
            )
            wait(proxy.FIRED.exists, "Synthetic transport fault did not fire", 50)
            receipt = json.loads(proxy.FIRED.read_text())
            if mode == "after_commit":
                check(
                    receipt["upstream_status"] == 200,
                    "Upstream had not accepted the write",
                )
                self.assert_values(item, {"WBC": "5.20"})
            else:
                wait(
                    lambda: any(
                        r["id"] not in old and r["status"] in {"review", "withheld"}
                        for r in self.rows("receipts", device_id=self.devices["cbc"])
                    ),
                    "Ambiguous write not held",
                    45,
                )
            # Native replay of the original result must not recreate an uncertain observation.
            check(
                self.result(
                    item, "FAULT-" + mode, "RUN-" + mode, values={"WBC": "5.20"}
                )["ack"]
                == "CA",
                "Duplicate result lost custody",
            )
            self.refresh()
            reports = self.reports(item)
            check(
                len(reports) == 1, "Expected one upstream report after uncertain write"
            )
            count = len(reports[0]["observations"])
            check(
                count == (1 if mode == "after_commit" else 0),
                "Uncertain result was duplicated or was posted on an unverified retry",
            )
            return {
                **receipt,
                "reports_after_replay": 1,
                "observations_after_replay": count,
            }
        finally:
            proxy.ARM.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--interactive", action="store_true")
    args = parser.parse_args()
    if os.environ.get("LABCONNECT_DEMO", "").lower() != "true":
        raise SystemExit("Start the standalone synthetic qualification environment")
    data: dict[str, Any] = {
        "started_at": datetime.now(UTC).isoformat(),
        "platform": platform.platform(),
        "status": "running",
        "checks": {},
    }
    default = (
        ROOT / "evidence" / "standalone-interactive.json"
        if args.interactive
        else OUTPUT
    )
    path = Path(os.environ.get("LABCONNECT_STANDALONE_EVIDENCE", default))

    def step(name, check_fn):
        start = time.monotonic()
        try:
            facts = check_fn()
        except Exception as exc:
            data["status"] = "failed"
            data["checks"][name] = {"status": "failed", "error": type(exc).__name__}
            private_json(path, data)
            raise
        data["checks"][name] = {
            "status": "pass",
            "elapsed_seconds": round(time.monotonic() - start, 3),
            **facts,
        }
        private_json(path, data)
        print(name + ": passed", flush=True)

    private_json(path, data)
    with contextlib.ExitStack() as resources:
        folder = Path(resources.enter_context(tempfile.TemporaryDirectory()))
        bench = Bench(resources, folder)
        step("independent_runtime", bench.isolate)
        step("native_gateway", lambda: bench.initialize(interactive=args.interactive))
        step("commission_and_map", bench.commission)
        if args.interactive:
            from tests.standalone_acceptance.interactive import run

            step("interactive_bench", lambda: run(bench))
            data["status"] = "pass"
            private_json(path, data)
            return
        from tests.standalone_acceptance.configured_workflow import (
            verify_configured_workflow,
        )

        step(
            "configured_once_stock_clinical_workflow",
            lambda: verify_configured_workflow(bench),
        )
        if path == OUTPUT:
            private_json(
                ROOT / "evidence" / "configure-once-workflow.json",
                {
                    "measured_at": datetime.now(UTC).isoformat(),
                    **data["checks"]["configured_once_stock_clinical_workflow"],
                },
            )
        step("barcode_and_partial_results", bench.query_and_result)
        step("explicit_push_and_report", bench.push_and_result)
        from tests.standalone_acceptance.native_delivery import verify_lost_ack

        step("lost_native_ack_and_authorized_rerun", lambda: verify_lost_ack(bench))
        step("serial_results_only", bench.chemistry)
        step("lost_response_after_commit", lambda: bench.uncertain("after_commit"))
        step("outcome_unknown_no_replay", lambda: bench.uncertain("before_forward"))
        step("signed_report_protected", bench.final_report)
        step("durable_edge_restart", lambda: verify_recovery(bench))
        from tests.standalone_acceptance.authority import verify_authority

        step("stock_authority_and_manual_entry", lambda: verify_authority(bench))
        data["status"] = "pass"
        private_json(path, data)


if __name__ == "__main__":
    main()
