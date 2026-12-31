"""Run on a disposable native CI VM with an unused CareLabConnect service name."""

import argparse
import base64
import hashlib
import json
import platform
import secrets
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent


class SmokeServer(ThreadingHTTPServer):
    secret: str
    token: str
    gateway: str
    enrolled: bool
    called: threading.Event
    program_seen: threading.Event
    device: dict
    receipt_seen: threading.Event
    allow_delivery: threading.Event
    delivered: threading.Event
    receipt_ok: bool
    first_receipt: dict


class Gateway(BaseHTTPRequestHandler):
    server: SmokeServer

    def log_message(self, *_):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        route = self.path.split("/")[-2]
        if route == "enroll" and body.get("credential") == self.server.secret:
            if self.server.enrolled:
                self.send_error(409)
                return
            self.server.enrolled = True
            reply = {
                "gateway_id": self.server.gateway,
                "token": self.server.token,
                "contract_version": 1,
            }
        elif self.headers.get("Authorization") != "Bearer " + self.server.token:
            self.send_error(403)
            return
        elif route == "config":
            self.server.called.set()
            if any(d.get("program") == "running" for d in body.get("devices", [])):
                self.server.program_seen.set()
            reply = {"devices": [self.server.device], "contract_version": 1}
        elif route == "receipt":
            if not self.server.receipt_seen.is_set():
                self.server.first_receipt = body
                self.server.receipt_seen.set()
            if not self.server.allow_delivery.is_set():
                self.send_error(503)
                return
            self.server.receipt_ok = (
                self.server.first_receipt == body
                and hashlib.sha256(
                    base64.b64decode(body["wire_b64"], validate=True)
                ).hexdigest()
                == body["digest"]
            )
            self.server.delivered.set()
            reply = {"receipt_id": str(uuid.uuid4()), "status": "pending"}
        else:
            self.send_error(404)
            return
        data = json.dumps(reply).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def command(*args):
    subprocess.run([str(a) for a in args], check=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument("--update", nargs=2, type=Path, metavar=("RELEASE", "FAILURE"))
    opts = parser.parse_args()
    linux = platform.system() == "Linux"
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        cert, key = work / "ca.pem", work / "server-key.pem"
        command(
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-days",
            "1",
            "-subj",
            "/CN=synthetic-edge-smoke",
            "-addext",
            "subjectAltName=IP:127.0.0.1",
            "-keyout",
            key,
            "-out",
            cert,
        )
        server = SmokeServer(("127.0.0.1", 0), Gateway)
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(cert, key)
        server.socket = tls.wrap_socket(server.socket, server_side=True)
        server.secret = secrets.token_urlsafe()
        server.token = secrets.token_urlsafe()
        server.gateway = str(uuid.uuid4())
        server.enrolled = False
        server.called = threading.Event()
        server.program_seen = threading.Event()
        with socket.socket() as available:
            available.bind(("127.0.0.1", 0))
            port = available.getsockname()[1]
        server.device = {
            "id": str(uuid.uuid4()),
            "profile": "cbc-hl7-v1",
            "gateway": {"handler": "hl7-2.5.1"},
            "status": "simulated",
            "capabilities": ["results"],
            "paused": False,
            "connection": {
                "transport": "mllp",
                "listen": f"127.0.0.1:{port}",
                "peer_ip": "127.0.0.1",
                "program": sys.executable,
            },
        }
        server.allow_delivery = threading.Event()
        server.receipt_seen = threading.Event()
        server.delivered = threading.Event()
        server.receipt_ok = False
        threading.Thread(target=server.serve_forever, daemon=True).start()
        enroll = work / "enrollment"
        enroll.write_text(server.secret, encoding="ascii")
        url = f"https://127.0.0.1:{server.server_port}/api/labconnect/v1/edge/"
        if linux:
            command(
                "sudo", "-n", HERE / "install-linux.sh", opts.binary, url, enroll, cert
            )
        else:
            command(
                "pwsh",
                "-File",
                HERE / "install-windows.ps1",
                "-Binary",
                opts.binary,
                "-Server",
                url,
                "-EnrollmentFile",
                enroll,
                "-CaFile",
                cert,
            )
        try:
            if not server.called.wait(30):
                raise RuntimeError(
                    "native service did not fetch configuration over verified TLS"
                )
            if linux:
                command("sudo", "-n", "systemctl", "stop", "care-labconnect")
            else:
                command("pwsh", "-Command", "Stop-Service CareLabConnect")
            server.called.clear()
            if linux:
                command("sudo", "-n", "systemctl", "start", "care-labconnect")
            else:
                command("pwsh", "-Command", "Start-Service CareLabConnect")
            if not server.called.wait(30):
                raise RuntimeError("native service did not reuse its saved credential")
            if not linux and not server.program_seen.wait(30):
                raise RuntimeError(
                    "the service account could not see a running program"
                )
            if opts.update:
                sys.path.insert(0, str(ROOT))
                from simulators.reference import cbc_result

                for attempt in range(30):
                    try:
                        receipt = cbc_result("127.0.0.1", port, "SYNTHETIC-UPDATE")
                        break
                    except ConnectionRefusedError:
                        if attempt == 29:
                            raise
                        time.sleep(0.5)
                assert receipt["ack"] == "CA" and server.receipt_seen.wait(15)
                prefix = ["sudo", "-n"] if linux else []
                command(
                    *prefix,
                    sys.executable,
                    "-m",
                    "tests.test_update_gateway_native",
                    *opts.update,
                    work,
                )
                server.allow_delivery.set()
                assert server.delivered.wait(120) and server.receipt_ok, (
                    "Queued receipt was not preserved across update and rollback"
                )
        finally:
            if linux:
                command("sudo", "-n", "systemctl", "stop", "care-labconnect")
            else:
                command("pwsh", "-Command", "Stop-Service CareLabConnect")
            server.shutdown()
            server.server_close()
        print(
            json.dumps(
                {
                    "platform": platform.system(),
                    "enrollment": "pass",
                    "config_tls": "pass",
                    "stop_start": "pass",
                    "update_rollback_and_queued_receipt": "pass"
                    if opts.update
                    else "not exercised",
                    "sha256": hashlib.sha256(opts.binary.read_bytes()).hexdigest(),
                }
            )
        )


if __name__ == "__main__":
    main()
