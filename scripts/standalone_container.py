"""Build the production image and exercise the shipped Compose stack in isolation."""

import hashlib
import http.client
import json
import os
import secrets
import subprocess
import tempfile
import time
import tomllib
from http.cookies import SimpleCookie
from pathlib import Path
from urllib.parse import urlencode
from uuid import uuid4

from standalone_smoke_html import LoginPage

ROOT = Path(__file__).resolve().parents[1]
DEPLOY = ROOT / "deploy/standalone"
VERSION = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
IMAGE = f"care-labconnect-server:{VERSION}"
AUTH = "/api/labconnect/v1/auth/"


def smoke(directory):
    build = ["docker", "build", "-f", str(DEPLOY / "Dockerfile"), "-t", IMAGE]
    if build_ca := os.getenv("LABCONNECT_BUILD_CA"):
        build.extend(["--secret", f"id=build_ca,src={Path(build_ca).resolve()}"])
    subprocess.run([*build, "."], cwd=ROOT, check=True)
    secret, password, facility = secrets.token_hex(32), secrets.token_hex(32), uuid4()
    values = {
        "LABCONNECT_SECRET_KEY": secrets.token_hex(32),
        "LABCONNECT_POSTGRES_PASSWORD": secret,
        "LABCONNECT_DATABASE_URL": f"postgresql://labconnect:{secret}@db:5432/labconnect",
        "LABCONNECT_TENANT": "container-smoke",
        "LABCONNECT_FACILITY_ID": str(facility),
        "LABCONNECT_ALLOWED_HOSTS": "localhost",
        "LABCONNECT_TRUSTED_ORIGINS": "https://localhost",
        "LABCONNECT_TRUST_PROXY": "true",
        "LABCONNECT_DEMO": "false",
        "LABCONNECT_PORT": "0",
        "CARE_API_URL": "https://care-api.example.invalid",
        "CARE_WEB_URL": "https://care.example.invalid",
        "CARE_SERVICE_USERNAME": "smoke",
        "CARE_SERVICE_PASSWORD": secrets.token_hex(32),
        "CARE_LOCATION_IDS": str(uuid4()),
    }
    env_file = directory / "smoke.env"
    env_file.write_text("".join(f"{k}={v}\n" for k, v in values.items()))
    compose_cmd = [
        "docker",
        "compose",
        "-p",
        "lcprod" + uuid4().hex[:12],
        "-f",
        str(DEPLOY / "compose.yaml"),
        "--env-file",
        str(env_file),
    ]
    env = {k: v for k, v in os.environ.items() if k not in values}
    env["LABCONNECT_ENV_FILE"] = str(env_file)

    def compose(*args, stdin=None):
        return subprocess.run(
            [*compose_cmd, *args],
            env=env,
            input=stdin,
            text=True,
            stdout=subprocess.PIPE,
            check=True,
        ).stdout.strip()

    cookies: SimpleCookie = SimpleCookie()

    def request(path, form=None):
        # The app receives this protocol header from its TLS-terminating reverse proxy.
        headers = {"Host": "localhost", "X-Forwarded-Proto": "https"}
        if cookies:
            headers["Cookie"] = "; ".join(f"{k}={m.value}" for k, m in cookies.items())
        if form is not None:
            headers.update(
                {
                    "Content-Type": "application/x-www-form-urlencoded",
                    "Origin": "https://localhost",
                }
            )
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            connection.request(
                "POST" if form is not None else "GET",
                path,
                body=urlencode(form) if form is not None else None,
                headers=headers,
            )
            response = connection.getresponse()
            for name, value in response.getheaders():
                if name.lower() == "set-cookie":
                    cookies.load(value)
            body = response.read()
            if form is not None:
                assert response.status in (302, 303)
                assert (
                    response.getheader("Location", "").rstrip("/")
                    == f"/facilities/{facility}"
                )
            elif response.status != 200:
                raise AssertionError(f"{path} returned HTTP {response.status}")
            return body
        finally:
            connection.close()

    def ready():
        for _ in range(60):
            try:
                if json.loads(request("/health/"))["mode"] == "standalone":
                    return
            except (OSError, http.client.HTTPException):
                pass
            time.sleep(0.5)
        raise RuntimeError("Production web service did not become ready")

    try:
        compose("up", "-d", "--no-build")
        port = int(compose("port", "web", "8000").rsplit(":", 1)[1])
        ready()
        login = LoginPage(request("/login"))
        resources = {
            *login.styles,
            "/static/standalone/care-logo.svg",
            "/THIRD_PARTY_NOTICES.txt",
        }
        checksums = {}
        for url in sorted(resources):
            source = ROOT / "standalone/static/standalone" / url.rsplit("/", 1)[-1]
            content = request(url)
            assert source.read_bytes() == content
            checksums[source.name] = hashlib.sha256(content).hexdigest()
        stamp = compose(
            "exec",
            "-T",
            "web",
            "python",
            "-c",
            "import shutil; from importlib.metadata import version; "
            "assert not shutil.which('node'); print(version('care-labconnect'))",
        )
        assert stamp == IMAGE.rsplit(":", 1)[1]
        assert compose("exec", "-T", "web", "id", "-u") == "10001"
        web = compose("ps", "-q", "web")
        readonly = subprocess.check_output(
            ["docker", "inspect", "-f", "{{.HostConfig.ReadonlyRootfs}}", web],
            text=True,
        ).strip()
        assert readonly == "true"
        compose(
            "exec",
            "-T",
            "web",
            "labconnect-server",
            "labconnect_operator",
            "smoke",
            "--roles",
            "read",
            "--password-stdin",
            stdin=password + "\n",
        )
        request(
            "/login",
            {
                "username": "smoke",
                "password": password,
                "csrfmiddlewaretoken": login.fields["csrfmiddlewaretoken"],
            },
        )
        signed = json.loads(request(AUTH + "session/"))
        assert signed["authenticated"] and signed["facility_id"] == str(facility)
        dashboard = request(f"/facilities/{facility}")
        assert b"Bench overview" in dashboard and b"Settings" in dashboard
        assert (
            cookies["labconnect_session"]["secure"]
            and cookies["labconnect_session"]["httponly"]
        )
        assert (
            cookies["labconnect_csrf"]["secure"]
            and not cookies["labconnect_session"]["domain"]
        )
        assert (
            json.loads(request(f"/api/labconnect/v1/facilities/{facility}/dashboard/"))[
                "gateways"
            ]
            == []
        )
        compose("restart", "worker", "web")
        port = int(compose("port", "web", "8000").rsplit(":", 1)[1])
        ready()
        assert json.loads(request(AUTH + "session/"))["authenticated"]
        assert {"web", "worker", "db"} <= set(
            compose("ps", "--services", "--status", "running").splitlines()
        )
        print(
            "Verified the production image, migrations, worker, Django console and local operator session."
        )
        return {
            "status": "pass",
            "command": "python3 scripts/standalone_container.py",
            "image": IMAGE,
            "installed_version": stamp,
            "node_on_runtime_path": False,
            "docker_image_id": subprocess.check_output(
                ["docker", "image", "inspect", "-f", "{{.Id}}", IMAGE], text=True
            ).strip(),
            "server_lock_sha256": hashlib.sha256(
                (DEPLOY / "requirements.lock").read_bytes()
            ).hexdigest(),
            "nonroot_uid": 10001,
            "read_only_root": True,
            "demo_mode": False,
            "secure_host_session_and_csrf": True,
            "local_role_login_over_proxy_boundary": True,
            "session_survived_web_and_worker_restart": True,
            "django_login_form_and_dashboard": True,
            "packaged_stylesheets": len(login.styles),
            "served_asset_sha256": checksums,
        }
    finally:
        compose("down", "-v", "--remove-orphans")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        report = smoke(Path(tmp))
    (ROOT / "evidence/standalone-containers.json").write_text(
        json.dumps(report, indent=2) + "\n"
    )
