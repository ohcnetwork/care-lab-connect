"""Commission the released CBC profile in a second, independently scoped installation."""

import argparse
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import urlopen

import psycopg
from jsonschema import Draft4Validator, FormatChecker
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict

from simulators.reference import CBC, ExchangeError, cbc_query, cbc_result
from tests.standalone_acceptance.client import (
    ROOT,
    STATE,
    Operator,
    Stock,
    check,
    load,
    private_json,
    wait,
)
from tests.standalone_acceptance.transport import (
    Agent,
    Relay,
    free_port,
    listener_ready,
)


@contextmanager
def isolated_database():
    dsn = os.environ["LABCONNECT_DATABASE_URL"]
    params = conninfo_to_dict(dsn)
    check(
        params.get("host") == "127.0.0.1"
        and params.get("port") == "55440"
        and params.get("dbname") == "labconnect"
        and params.get("user") == "labconnect",
        "Second-site qualification requires the isolated demo PostgreSQL server.",
    )
    name = "lc_site_" + secrets.token_hex(8)
    ident = sql.Identifier(name)
    password = secrets.token_urlsafe(32)
    with psycopg.connect(dsn, autocommit=True) as admin:
        admin.execute(
            sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                ident, sql.Literal(password)
            )
        )
        try:
            admin.execute(sql.SQL("CREATE DATABASE {} OWNER {}").format(ident, ident))
            try:
                yield f"postgresql://{name}:{password}@127.0.0.1:55440/{name}"
            finally:
                admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(ident))
        finally:
            admin.execute(sql.SQL("DROP ROLE {}").format(ident))


def stop(process):
    process.terminate()
    try:
        process.wait(timeout=12)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


def exercise(original_facility, original_order, original_definition):
    params = conninfo_to_dict(os.environ["LABCONNECT_DATABASE_URL"])
    check(
        STATE.resolve().parent == (ROOT / ".standalone-demo").resolve()
        and STATE.name.startswith("second-site-")
        and params.get("host") == "127.0.0.1"
        and params.get("port") == "55440"
        and params.get("dbname") == params.get("user")
        and params["dbname"].startswith("lc_site_")
        and os.environ.get("LABCONNECT_DEMO", "").lower() == "true",
        "Expected the temporary second-site fixture directory and database.",
    )
    stages: list[str] = []
    try:
        qualify_site(original_facility, original_order, original_definition, stages)
    finally:
        private_json(STATE / "verified.json", stages)


def verify_contract(route, method, response):
    contract = json.loads((ROOT / "contracts/standalone-openapi-v1.json").read_text())
    path = "/api/labconnect/v1/facilities/{facility_id}/" + route
    definition = contract["paths"][path][method]["responses"]["200"]["content"][
        "application/json"
    ]["schema"]

    # Translate the OpenAPI 3.0 nullable keyword for a Draft 4 validator.
    def nullable(node):
        if isinstance(node, list):
            return [nullable(n) for n in node]
        if not isinstance(node, dict):
            return node
        converted = {k: nullable(v) for k, v in node.items() if k != "nullable"}
        if node.get("nullable"):
            converted["type"] = [node["type"], "null"]
        return converted

    Draft4Validator(nullable(definition), format_checker=FormatChecker()).validate(
        response
    )


def commission(api, site, login_args, stages, verify_result):
    """Commission the released manifest through the CLI, the edge and the native wire."""
    gate = api.post(api.lab + "enroll/", {"name": "Second site reference gateway"})
    conf = json.loads((ROOT / "profiles/sites/demo-west-activities.json").read_text())
    port = free_port()
    conf.update(facility_id=site["facility_id"], gateway_id=gate["gateway_id"])
    conf["connection"]["listen"] = f"127.0.0.1:{port}"
    catalog_response = api.get(api.lab + "activities/")
    verify_contract("activities/", "get", catalog_response)
    matches = [
        a for a in catalog_response["results"] if a["slug"] == site["panels"]["cbc"]
    ]
    check(len(matches) == 1, "Expected one exact second-site CBC activity")
    conf["activities"] = [{"id": matches[0]["id"], "slug": matches[0]["slug"]}]
    path = STATE / "site.json"
    private_json(path, conf)

    def cli(action, *args, fail=False):
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "labconnect.site_config",
                action,
                str(path),
                *login_args,
                *args,
            ],
            capture_output=True,
            text=True,
            timeout=45,
        )
        if fail:
            check(result.returncode != 0, "Invalid commissioning action succeeded")
            return result.stderr
        if result.returncode != 0:
            raise RuntimeError(f"{action} failed ({result.stderr.strip()})")
        return json.loads(result.stdout)

    device = cli("bind")
    check(cli("bind")["id"] == device["id"], "Binding retry duplicated a device")
    cli("activate-simulation", fail=True)
    stages.append("binding_replay_and_precommission_hold")
    with ExitStack() as stack:
        relay = Relay(STATE, api.url)
        stack.callback(relay.close)
        edge = Agent(STATE, relay, gate["credential"])
        stack.callback(edge.close)
        edge.start()
        wait(lambda: listener_ready(port, edge), "Second site CBC listener unavailable")
        barcode = "CONFIG-CBC"
        check(
            cbc_result("127.0.0.1", port, barcode)["ack"] == "CA",
            "Second site test was not durably captured",
        )

        def receipt():
            return next(
                (
                    r["id"]
                    for r in api.get(api.lab + "dashboard/")["receipts"]
                    if r.get("accession") == barcode and r["device_id"] == device["id"]
                ),
                None,
            )

        captured = wait(receipt, "Second site's commissioning receipt never arrived")
        cli(
            "commission",
            "--receipt-id",
            captured,
            "--barcode",
            barcode,
            "--connection-checked",
        )
        stages.append("real_mllp_receipt_commissioned")
        check(
            "HTTP 400" in cli("activate-simulation", fail=True),
            "Draft device activated without activity approval",
        )
        reviewed = cli("preview-activities")
        verify_contract("devices/{pk}/activities/preview/", "post", reviewed)
        check(
            not reviewed["blockers"] and reviewed["expected_revision"] == 0,
            "New site's profile did not match initial catalog",
        )
        panel = reviewed["activities"][0]
        check(
            panel["id"] == conf["activities"][0]["id"],
            "Preview selected a different activity",
        )
        check(
            any(row["type"] == "EDTA" for row in panel["specimens"]),
            "Preview omitted the CARE specimen definition",
        )
        expected = {
            site["definitions"][code]["id"]: code for code in ("HGB", "WBC", "PLT")
        }
        check(
            {row["id"]: row["source_code"] for row in panel["observations"]}
            == expected,
            "Preview resolved an unintended definition or analyzer assay",
        )
        preview_file = STATE / "reviewed.json"
        private_json(preview_file, reviewed)
        confirmation = ("approve-activities", "--preview-file", str(preview_file))
        ack = cli(*confirmation)
        verify_contract("devices/{pk}/activities/", "post", ack)
        check(
            ack == cli(*confirmation) and ack["activity_revision"] == 1,
            "Replaying the approval altered the persisted revision",
        )
        private_json(preview_file, {**reviewed, "expected_revision": 8})
        check(
            "HTTP 409" in cli(*confirmation, fail=True),
            "Stale activity confirmation was accepted",
        )
        stages.extend(
            [
                "exact_stock_activity_specimen_and_observations_previewed",
                "single_approval_replay_and_stale_revision_conflict",
            ]
        )
        cli("activate-simulation")

        def query_when_active():
            # A freshly activated server may respond before the edge has polled its
            # new configuration. Probe an unknown accession to avoid claiming work.
            try:
                return (
                    cbc_query("127.0.0.1", port, "LC-SETUP-READINESS")["status"] == "NF"
                )
            except (ConnectionError, ExchangeError):
                return False

        wait(query_when_active, "The activated edge listener did not become ready")
        reply = cbc_query("127.0.0.1", port, site["orders"]["scan"]["accession"])
        check(
            reply["status"] == "OK"
            and sorted(w["order_code"] for w in reply["work"]) == ["HGB", "PLT", "WBC"],
            "Second facility did not receive its configured panel",
        )
        stages.append("site_activation_and_native_query")
        verify_result(port)


def qualify_site(original_facility, original_order, original_definition, stages):
    site = load("seed.json")
    check(
        site["facility_id"] != original_facility, "Second facility was not independent"
    )
    username = "west-operator"
    password = secrets.token_urlsafe(32)
    secret_file = STATE / "operator-password"
    secret_file.write_text(password + "\n")
    secret_file.chmod(0o600)
    command = [sys.executable, "-m", "django"]
    subprocess.run([*command, "migrate", "--noinput", "--verbosity", "0"], check=True)
    subprocess.run(
        [
            *command,
            "labconnect_operator",
            username,
            "--roles",
            "manage",
            "review",
            "approve",
            "--password-stdin",
        ],
        input=password + "\n",
        text=True,
        check=True,
        stdout=subprocess.DEVNULL,
    )
    origin = os.environ["LABCONNECT_URL"]
    stages.append("independent_application_database_role_and_stock_facility")
    with ExitStack() as stack:
        stream = stack.enter_context((STATE / "second-site-service.log").open("wb"))
        for args in (
            [
                sys.executable,
                "-m",
                "gunicorn",
                "lc_server.wsgi:application",
                "--bind",
                urlsplit(origin).netloc,
                "--workers",
                "2",
                "--threads",
                "4",
                "--timeout",
                "50",
            ],
            [*command, "labconnect_worker"],
        ):
            process = subprocess.Popen(args, stdout=stream, stderr=subprocess.STDOUT)
            stack.callback(stop, process)

        def health():
            try:
                with urlopen(origin + "/health/", timeout=2) as response:
                    return response.status == 200
            except URLError:
                return False

        wait(health, "Second application did not start.")
        operator = Operator(
            {
                "username": username,
                "password": password,
                "facility_id": site["facility_id"],
            }
        )
        stock_user = Stock(load("care-actor.json"))
        service = Stock(
            {
                "username": os.environ["CARE_SERVICE_USERNAME"],
                "facility_id": site["facility_id"],
                "password": Path(os.environ["CARE_SERVICE_PASSWORD_FILE"])
                .read_text()
                .strip(),
            }
        )
        denied = operator.session.get(
            origin + f"/api/labconnect/v1/facilities/{original_facility}/dashboard/",
            timeout=5,
        )
        check(
            denied.status_code == 403, "Local operator could read the other facility."
        )
        other = service.session.get(
            service.url
            + f"/api/v1/facility/{original_facility}/service_request/{original_order}/",
            timeout=10,
        )
        check(
            other.status_code in (403, 404),
            "CARE service identity could read the other facility's order.",
        )
        stages.append("operator_and_care_service_denied_other_facility")

        def result(port):
            snapshot = operator.get(operator.lab + "dashboard/")
            mapping = snapshot["mappings"][0]
            device_id = snapshot["devices"][0]["id"]
            rejected = operator.session.post(
                origin + operator.lab + "mappings/",
                json={
                    **{
                        k: mapping[k]
                        for k in (
                            "source_code",
                            "unit",
                            "coding_system",
                            "method",
                            "direction",
                            "specimen_type",
                        )
                    },
                    "device_id": device_id,
                    "definition_id": original_definition,
                },
                timeout=15,
            )
            check(rejected.status_code == 400, "Foreign CARE definition was accepted.")
            check(
                snapshot["devices"][0]["activity_revision"] == 1
                and [a["slug"] for a in snapshot["devices"][0]["activities"]]
                == [site["panels"]["cbc"]],
                "Device lacked its single approved CARE activity.",
            )
            item = site["orders"]["scan"]
            check(
                cbc_result(
                    "127.0.0.1", port, item["accession"], "SITE2-RESULT", "SITE2-RUN"
                )["ack"]
                == "CA",
                "CBC custody ACK missing.",
            )
            report_path = f"/api/v1/patient/{site['patient']}/diagnostic_report/"

            def posted():
                listed = stock_user.get(
                    report_path + "?service_request=" + item["service_request"]
                )["results"]
                if not listed:
                    return False
                check(len(listed) == 1, "Unexpected second-facility report count.")
                report = stock_user.get(report_path + listed[0]["id"] + "/")
                observations = report["observations"]
                if len(observations) < len(CBC):
                    return False
                check(
                    report["status"] == "preliminary",
                    "The new installation changed report release state.",
                )
                check(
                    all(
                        o["created_by"]["id"] == site["service_account_id"]
                        for o in observations
                    ),
                    "Wrong CARE service attribution.",
                )
                observed = {
                    o["observation_definition"]["id"]: Decimal(o["value"]["value"])
                    for o in observations
                }
                expected = {
                    site["definitions"][k]["id"]: Decimal(v) for k, v in CBC.items()
                }
                check(
                    len(observations) == len(expected) and observed == expected,
                    "Second site's observations do not match its own approved catalog.",
                )
                return True

            wait(posted, "Second-site CARE observations were not posted.", 75)
            stages.extend(
                [
                    "other_site_definition_rejected",
                    "native_result_to_preliminary_report_with_local_definitions",
                ]
            )

        commission(
            operator,
            site,
            [
                "--labconnect",
                origin,
                "--operator",
                username,
                "--password-file",
                str(secret_file),
            ],
            stages,
            result,
        )


def run():
    check(
        STATE == ROOT / ".standalone-demo"
        and STATE.is_dir()
        and os.environ.get("LABCONNECT_DEMO", "").lower() == "true"
        and os.environ["LC_STOCK_CARE_URL"] == "http://127.0.0.1:9000",
        "Run second-site qualification against the dedicated standalone demo only.",
    )
    primary = load("seed.json")
    artifact = ROOT / "evidence/standalone-second-site.json"
    results = {
        "status": "failed",
        "started_at": datetime.now(UTC).isoformat(),
        "command": "python -m tests.standalone_acceptance.second_site",
        "profile": "cbc-hl7-v1",
        "topology": "Two facilities on one stock CARE server, with separate Lab Connect installations and databases.",
    }
    try:
        with tempfile.TemporaryDirectory(dir=STATE, prefix="second-site-") as name:
            folder = Path(name)
            results["phase"] = "stock_fixture"
            # Isolate fixture files from the primary demonstration. Reuse its stock server
            # and terminology unchanged. Bootstrap creates a new local facility and role.
            subprocess.run(
                [
                    "bash",
                    "-ec",
                    'source deploy/standalone/demo-env.sh; stock_env; export LC_STATE="$1"; exec python -c "from tests.standalone_acceptance.seed import main; main(existing_terminology=True)"',
                    "stock-fixture",
                    name,
                ],
                cwd=ROOT,
                check=True,
            )
            results["phase"] = "private_database"
            with isolated_database() as database:
                env = {
                    **os.environ,
                    "LC_STATE": name,
                    "LABCONNECT_DATABASE_URL": database,
                    "LABCONNECT_TENANT": "west-" + secrets.token_hex(6),
                    "LABCONNECT_SECRET_KEY": secrets.token_hex(48),
                    "LABCONNECT_URL": f"http://127.0.0.1:{free_port()}",
                    "CARE_API_URL": os.environ["LC_STOCK_CARE_URL"],
                }
                results["phase"] = "operator_gateway_and_clinical_checks"
                attempt = subprocess.run(
                    [
                        "bash",
                        "-ec",
                        'source "$LC_STATE/care-connection.env"; exec "$@"',
                        "second-installation",
                        sys.executable,
                        "-m",
                        "tests.standalone_acceptance.second_site",
                        "--exercise",
                        primary["facility_id"],
                        primary["orders"]["scan"]["service_request"],
                        primary["definitions"]["WBC"]["id"],
                    ],
                    check=False,
                    cwd=ROOT,
                    env=env,
                )
                progress = folder / "verified.json"
                if progress.exists():
                    results["checks"] = json.loads(progress.read_text())
                if attempt.returncode:
                    # Keep process diagnostics only in the private demo state.
                    for filename in ("second-site-service.log", "agent.log"):
                        path = folder / filename
                        if path.is_file():
                            shutil.copy(
                                path, STATE / ("failed-second-site-" + filename)
                            )
                    raise RuntimeError(
                        "Second-site qualification failed; see the command output and private diagnostics."
                    )
            results.update(status="pass", phase="complete")
    except Exception as exc:
        results["error"] = type(exc).__name__
        raise
    finally:
        results["finished_at"] = datetime.now(UTC).isoformat()
        private_json(artifact, results)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--exercise", nargs=3, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.exercise:
        exercise(*args.exercise)
    else:
        run()
