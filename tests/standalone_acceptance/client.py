"""HTTP clients used only by the isolated synthetic standalone qualification."""

import json
import os
import tempfile
import time
from pathlib import Path
from urllib.parse import urlsplit

import requests

ROOT = Path(__file__).resolve().parents[2]
STATE = Path(os.environ.get("LC_STATE", ROOT / ".standalone-demo"))


def loopback(name, default):
    value = os.environ.get(name, default).rstrip("/")
    url = urlsplit(value)
    if url.scheme != "http" or url.hostname not in {"localhost", "127.0.0.1", "::1"}:
        raise ValueError(
            f"{name} must be a loopback HTTP endpoint for the synthetic qualification"
        )
    return value


def load(name):
    return json.loads((STATE / name).read_text())


def check(condition, message):
    if not condition:
        raise AssertionError(message)


def wait(check, description, timeout=35):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if result := check():
            return result
        time.sleep(0.15)
    raise TimeoutError(description)


def private_json(path, data):
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as stream:
        json.dump(data, stream, indent=2, sort_keys=True)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(stream.name, path)


def private_text(path: Path, content: str):
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as f:
        f.write(content)
    os.replace(f.name, path)


class HTTP:
    def __init__(self, url):
        self.url = url
        self.session = requests.Session()
        self.session.trust_env = False

    def request(self, method, path, data=None, expected=200):
        response = self.session.request(method, self.url + path, json=data, timeout=30)
        if response.status_code != expected:
            raise RuntimeError(
                f"{method} {path.split('?')[0]}: HTTP {response.status_code} (expected {expected})"
            )
        return response.json() if response.content else {}

    def post(self, path, data):
        return self.request("POST", path, data)

    def get(self, path):
        try:
            return self.request("GET", path)
        except requests.ConnectionError:
            # Gunicorn can close an idle HTTP/1.1 connection between successful
            # observations. Repeat the read on a fresh connection once.
            return self.request("GET", path)


class Stock(HTTP):
    def __init__(self, account):
        super().__init__(
            loopback(
                "LC_STOCK_CARE_URL",
                os.environ.get("CARE_API_URL", "http://127.0.0.1:9000"),
            )
        )
        self.facility = account["facility_id"]
        self.core = f"/api/v1/facility/{self.facility}/"
        token = self.post(
            "/api/v1/auth/login/", {k: account[k] for k in ("username", "password")}
        )
        self.session.headers["Authorization"] = "Bearer " + token["access"]


class Operator(HTTP):
    def __init__(self, account):
        super().__init__(loopback("LABCONNECT_URL", "http://127.0.0.1:3000"))
        base = "/api/labconnect/v1/auth/"
        self.session.headers["X-CSRFToken"] = self.get(base + "session/")["csrf_token"]
        auth = self.post(
            base + "login/", {k: account[k] for k in ("username", "password")}
        )
        self.session.headers["X-CSRFToken"] = auth["csrf_token"]
        self.facility = account["facility_id"]
        self.lab = f"/api/labconnect/v1/facilities/{self.facility}/"
