"""Ephemeral TLS relay and native agent/PTY lifecycle for a loopback lab."""

import http.client
import json
import socket
import ssl
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import SplitResult, urlsplit

from tests.standalone_acceptance.client import ROOT


class RelayServer(ThreadingHTTPServer):
    online: threading.Event
    backend: SplitResult
    before_confirm: threading.Event
    allow_confirm: threading.Event


class RelayHandler(BaseHTTPRequestHandler):
    server: RelayServer

    def log_message(self, *_):
        pass

    def forward(self):
        if not self.path.startswith("/api/labconnect/v1/edge/"):
            self.send_error(404)
            return
        if not self.server.online.is_set():
            self.send_error(503, "Local WAN outage")
            return
        if self.path.endswith("/confirm/") and not self.server.allow_confirm.is_set():
            self.server.before_confirm.set()
            if not self.server.allow_confirm.wait(8):
                self.send_error(504, "Test barrier timed out")
                return
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 <= size <= 2 << 20:
                self.send_error(413)
                return
            body = self.rfile.read(size) if size else None
            headers = {
                k: self.headers[k]
                for k in ("Authorization", "Content-Type", "X-Labconnect-Version")
                if k in self.headers
            }
            core = http.client.HTTPConnection(
                self.server.backend.hostname or "127.0.0.1",
                self.server.backend.port,
                timeout=10,
            )
            try:
                core.request(self.command, self.path, body, headers=headers)
                upstream = core.getresponse()
                response = upstream.read()
                self.send_response(upstream.status)
                self.send_header(
                    "Content-Type",
                    upstream.getheader("Content-Type", "application/json"),
                )
                self.send_header("Content-Length", str(len(response)))
                self.end_headers()
                self.wfile.write(response)
            finally:
                core.close()
        except (ConnectionError, OSError, http.client.HTTPException):
            self.close_connection = True

    do_GET = forward
    do_POST = forward


class Relay:
    def __init__(self, directory, backend_url):
        self.cert = directory / "ca.pem"
        key = directory / "key.pem"
        subprocess.run(
            [
                "openssl",
                "req",
                "-x509",
                "-newkey",
                "rsa:2048",
                "-sha256",
                "-nodes",
                "-days",
                "1",
                "-subj",
                "/CN=Lab Connect synthetic loopback",
                "-addext",
                "subjectAltName=IP:127.0.0.1",
                "-keyout",
                str(key),
                "-out",
                str(self.cert),
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.minimum_version = ssl.TLSVersion.TLSv1_2
        tls.load_cert_chain(self.cert, key)
        self.server = RelayServer(("127.0.0.1", 0), RelayHandler)
        self.server.socket = tls.wrap_socket(self.server.socket, server_side=True)
        self.server.backend = urlsplit(backend_url)
        self.online = self.server.online = threading.Event()
        self.online.set()
        self.server.before_confirm = threading.Event()
        self.server.allow_confirm = threading.Event()
        self.server.allow_confirm.set()
        self.url = (
            f"https://127.0.0.1:{self.server.server_port}/api/labconnect/v1/edge/"
        )
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()


class Agent:
    def __init__(self, directory, relay, credential):
        self.binary = ROOT / "dist/labconnect-agent-linux-amd64"
        token = directory / "enrollment"
        token.write_text(credential)
        token.chmod(0o600)
        state = directory / "edge"
        state.mkdir(mode=0o700)
        self.config = directory / "agent.json"
        self.config.write_text(
            json.dumps(
                {
                    "server": relay.url,
                    "ca_file": str(relay.cert),
                    "credential_file": str(token),
                    "state_dir": str(state),
                    "poll_ms": 250,
                }
            )
        )
        self.config.chmod(0o600)
        self.log = (directory / "agent.log").open("ab")
        self.process: Any = None

    def start(self):
        self.process = subprocess.Popen(
            [self.binary, "run", "-config", self.config],
            stdout=self.log,
            stderr=self.log,
            stdin=subprocess.DEVNULL,
        )

    def stop(self, crash=False):
        if self.process is not None and self.process.poll() is None:
            if crash:
                self.process.kill()
            else:
                self.process.terminate()
            self.process.wait(timeout=10)

    def close(self):
        self.stop()
        self.log.close()


def free_port():
    with socket.create_server(("127.0.0.1", 0)) as server:
        return server.getsockname()[1]


def listener_ready(port, agent):
    if agent.process.poll() is not None:
        raise RuntimeError(f"edge exited with status {agent.process.returncode}")
    try:
        with socket.create_connection(("127.0.0.1", port), 0.3):
            return True
    except OSError:
        return False
