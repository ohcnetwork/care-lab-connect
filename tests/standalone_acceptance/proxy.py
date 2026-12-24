"""Loopback synthetic fault injection on a real CARE request, armed only by local file."""

import http.client
import json
import os
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

from tests.standalone_acceptance.client import STATE, loopback, private_json

ARM = STATE / "test-care-fault.json"
FIRED = STATE / "test-care-fault-result.json"
UPSTREAM = urlsplit(loopback("LC_STOCK_CARE_URL", "http://127.0.0.1:9000"))
LOCK = threading.Lock()


def arm(mode, target="observation"):
    if target not in {"observation", "report_create"}:
        raise ValueError("Unsupported CARE fault target")
    if mode not in {"before_forward", "after_commit"}:
        raise ValueError("Unsupported test fault")
    if ARM.exists():
        raise RuntimeError("Another CARE fault has already been armed")
    FIRED.unlink(missing_ok=True)
    private_json(ARM, {"mode": mode, "target": target})


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def forward(self):
        if not self.path.startswith("/api/v1/"):
            self.send_error(404)
            return
        size = int(self.headers.get("Content-Length", 0))
        if not 0 <= size <= 2 << 20:
            self.send_error(413)
            return
        body = self.rfile.read(size) if size else None
        fault = None
        target = None
        if self.path.endswith("/upsert_observations/"):
            target = "observation"
        elif self.path.endswith("/diagnostic_report/"):
            target = "report_create"
        if self.command == "POST" and target:
            with LOCK:
                if ARM.exists():
                    armed = json.loads(ARM.read_text())
                    if armed.get("target", "observation") == target:
                        fault = armed["mode"]
                        ARM.unlink()

        def disconnect(upstream_status):
            private_json(
                FIRED,
                {"mode": fault, "target": target, "upstream_status": upstream_status},
            )
            self.close_connection = True
            self.connection.shutdown(socket.SHUT_RDWR)

        if fault == "before_forward":
            disconnect(None)
            return
        upstream = http.client.HTTPConnection(
            UPSTREAM.hostname or "localhost", UPSTREAM.port, timeout=20
        )
        try:
            headers = {
                n: self.headers[n]
                for n in ("Content-Type", "Accept", "Authorization")
                if n in self.headers
            }
            upstream.request(self.command, self.path, body, headers=headers)
            res = upstream.getresponse()
            payload = res.read()
            if fault == "after_commit":
                disconnect(res.status)
                return
            self.send_response(res.status)
            self.send_header(
                "Content-Type", res.getheader("Content-Type", "application/json")
            )
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
        except (OSError, http.client.HTTPException):
            self.close_connection = True
        finally:
            upstream.close()

    do_POST = do_GET = do_PUT = do_PATCH = forward


if __name__ == "__main__":
    if os.environ.get("LABCONNECT_DEMO", "").lower() != "true":
        raise SystemExit("The CARE test proxy is for the local synthetic lab")
    ThreadingHTTPServer(("127.0.0.1", 19081), Handler).serve_forever()
