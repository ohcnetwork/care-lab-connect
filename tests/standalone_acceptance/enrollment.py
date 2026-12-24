"""Verify the packaged provisioning helper and installed gateway contract on a synthetic lab."""

import contextlib
import hashlib
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
import uuid
import zipfile
from pathlib import Path

import requests

from tests.standalone_acceptance.client import ROOT, Operator, load, private_json
from tests.standalone_acceptance.transport import Agent, Relay


def check(condition, message):
    if not condition:
        raise AssertionError(message)


def verify():
    account = load("operator.json")
    operator = Operator(account)
    route = operator.lab + "dashboard/"
    check(operator.get(route)["demo"], "Use a synthetic standalone lab for this check")
    with tempfile.TemporaryDirectory(prefix="labconnect-enrollment-") as tmp:
        directory = Path(tmp)

        def wait_seen(after=None):
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                if edge.process is None or edge.process.poll() is not None:
                    raise RuntimeError(
                        "Gateway exited before its authenticated heartbeat"
                    )
                record = next(
                    g for g in operator.get(route)["gateways"] if g["id"] == gateway
                )
                if record["last_seen"] and record["last_seen"] != after:
                    return record["last_seen"]
                time.sleep(0.15)
            raise TimeoutError("Standalone server did not receive a gateway heartbeat")

        with zipfile.ZipFile(ROOT / "dist/labconnect-agent-linux-amd64.zip") as bundle:
            script = directory / "enroll.py"
            script.write_bytes(bundle.read("enroll.py"))
        name = "Synthetic CLI commissioning " + uuid.uuid4().hex[:10]
        output = directory / "issued-code"
        args = [
            sys.executable,
            str(script),
            "--server",
            operator.url,
            "--username",
            account["username"],
            "--password-stdin",
            "--name",
            name,
            "--output",
            str(output),
        ]
        first = subprocess.run(
            args, input=account["password"] + "\n", capture_output=True, text=True
        )
        if first.returncode:
            raise RuntimeError(
                f"Packaged enrollment helper failed with exit status {first.returncode}"
            )
        gateways = [g for g in operator.get(route)["gateways"] if g["name"] == name]
        check(len(gateways) == 1, "Expected exactly one local gateway issuance")
        gateway = gateways[0]["id"]
        try:
            code = output.read_text().strip()
            check(bool(code) and len(code) > 20, "Missing issued enrollment credential")
            check(
                stat.S_IMODE(output.stat().st_mode) == 0o600,
                "Credential file was not private",
            )
            check(
                code not in first.stdout + first.stderr,
                "Enrollment helper printed the credential",
            )
            duplicate = subprocess.run(
                args, input=account["password"] + "\n", capture_output=True, text=True
            )
            check(
                duplicate.returncode != 0 and output.read_text().strip() == code,
                "Existing credential was overwritten",
            )
            with contextlib.ExitStack() as stack:
                relay = Relay(directory, backend_url=operator.url)
                stack.callback(relay.close)
                edge = Agent(directory, relay, code)
                stack.callback(edge.close)
                edge.start()
                wait_seen()
                with requests.Session() as unauth:
                    unauth.trust_env = False
                    replay = unauth.post(
                        relay.url + "enroll/",
                        json={"credential": code},
                        verify=os.fspath(relay.cert),
                        timeout=8,
                        allow_redirects=False,
                    )
                check(
                    replay.status_code in {401, 403},
                    "Consumed credential was accepted again",
                )
                edge.stop()
                (directory / "enrollment").unlink()
                output.unlink()
                last_seen = next(
                    g["last_seen"]
                    for g in operator.get(route)["gateways"]
                    if g["id"] == gateway
                )
                edge.start()
                wait_seen(after=last_seen)
                check(
                    code.encode() not in (directory / "agent.log").read_bytes(),
                    "Gateway logged a credential",
                )
        finally:
            operator.post(operator.lab + f"gateways/{gateway}/revoke/", {})
        revoked = next(g for g in operator.get(route)["gateways"] if g["id"] == gateway)
        check(revoked["revoked"], "Standalone gateway revocation was not persisted")
        return {
            "status": "pass",
            "command": "python -m tests.standalone_acceptance.enrollment",
            "packaged_cli_session_csrf": "pass",
            "private_exclusive_output": "pass",
            "tls_gateway_contract": 1,
            "consumed_code_replay": replay.status_code,
            "restart_after_removing_enrollment_file": "pass",
            "manager_revocation": "pass",
            "build_sha256": {
                name: hashlib.sha256((ROOT / "dist" / name).read_bytes()).hexdigest()
                for name in (
                    "labconnect-agent-linux-amd64",
                    "labconnect-agent-windows-amd64.exe",
                    "labconnect-agent-linux-amd64.zip",
                    "labconnect-agent-windows-amd64.zip",
                )
            },
        }


if __name__ == "__main__":
    report = verify()
    private_json(ROOT / "evidence/standalone-edge.json", report)
    print(json.dumps(report))
