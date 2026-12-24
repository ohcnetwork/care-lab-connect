"""Apply one site's instrument configuration with a Lab Connect operator account."""

import argparse
import getpass
import json
import os
import sys
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID

import requests
from jsonschema import ValidationError

from labconnect.protocol import ProtocolError, validate_site


class ConfigError(Exception):
    pass


class Operator:
    def __init__(self, origin, facility):
        parts = urlsplit(origin)
        loopback = parts.hostname in {"localhost", "127.0.0.1", "::1"}
        if (
            not parts.hostname
            or parts.username
            or parts.password
            or parts.query
            or parts.fragment
            or parts.path not in {"", "/"}
            or (parts.scheme != "https" and not (loopback and parts.scheme == "http"))
        ):
            raise ConfigError(
                "Use an HTTPS origin. Loopback HTTP is supported for the demo."
            )
        self.facility = str(UUID(facility))
        self.root = origin.rstrip("/") + "/api/labconnect/v1/"
        self.base = self.root + f"facilities/{self.facility}/"
        self.session = requests.Session()
        self.session.headers.update(Origin=origin.rstrip("/"))
        self.signed_in = False

    def sign_in(self, username, password):
        session = self.request(self.root, "auth/session/")
        self.session.headers.update({"X-CSRFToken": session["csrf_token"]})
        result = self.request(
            self.root, "auth/login/", {"username": username, "password": password}
        )
        if not result.get("authenticated"):
            raise ConfigError("The operator login did not return an active session.")
        self.signed_in = True
        self.session.headers.update({"X-CSRFToken": result["csrf_token"]})
        if result.get("facility_id") != self.facility:
            raise ConfigError(
                "The manifest facility does not match the operator's installation."
            )

    def close(self):
        try:
            if self.signed_in:
                self.request(self.root, "auth/logout/", {})
        finally:
            self.session.close()

    def call(self, route, data=None):
        return self.request(self.base, route, data)

    def request(self, base, route, data=None):
        response = self.session.request(
            "GET" if data is None else "POST",
            base + route,
            json=data,
            timeout=(5, 25),
            allow_redirects=False,
        )
        if not 200 <= response.status_code < 300:
            raise ConfigError(
                f"HTTP {response.status_code} for {route}. Check credentials, scope, approvals and expected versions."
            )
        return response.json()


def apply(
    operator,
    config,
    stage,
    *,
    barcode=None,
    receipt_id=None,
    connection_checked=False,
    preview=None,
):
    """Run one resumable operator action through the facility API."""
    validate_site(config)
    snapshot = operator.call("dashboard/")
    gateway = config["gateway_id"]
    if not any(g["id"] == gateway and not g["revoked"] for g in snapshot["gateways"]):
        raise ConfigError("The selected gateway is absent or revoked at this facility.")
    fields = dict(
        name=config["device"],
        profile=config["profile"],
        mode=config["mode"],
        connection=config["connection"],
        capabilities=config["capabilities"],
    )
    candidates = [
        d
        for d in snapshot["devices"]
        if d["gateway_id"] == gateway and d["name"] == fields["name"]
    ]
    if stage == "bind" and not candidates:
        return operator.call("devices/", {"gateway_id": gateway, **fields})
    if len(candidates) != 1 or any(candidates[0][k] != v for k, v in fields.items()):
        raise ConfigError(
            "The manifest must match one bound instrument, connection and profile exactly."
        )
    device = candidates[0]
    ident = device["id"]
    if stage == "bind":
        return {"id": ident, "status": device["status"]}
    if stage == "commission":
        if not receipt_id or not barcode or not connection_checked:
            raise ConfigError(
                "Commission requires the actual test receipt, scanned barcode and confirmed connection."
            )
        operator.call(
            f"devices/{ident}/commission/",
            {
                "receipt_id": str(UUID(receipt_id)),
                "barcode": barcode,
                "connection_ok": True,
            },
        )
        return {"id": ident, "commissioned": True}
    if stage in {"preview-activities", "approve-activities"}:
        if "activities" not in config or not snapshot.get("activity_setup"):
            raise ConfigError(
                "Use an activity manifest on a standalone installation with activity assignment support."
            )
        selection = {
            "activities": config["activities"],
            "overrides": config.get("overrides", []),
        }
        endpoint = f"devices/{ident}/activities/"
        if stage == "preview-activities":
            return operator.call(endpoint + "preview/", selection)
        if (
            not isinstance(preview, dict)
            or type(preview.get("expected_revision")) is not int
            or not isinstance(preview.get("preview_token"), str)
        ):
            raise ConfigError(
                "Approve using --preview-file from the reviewed preview of this manifest."
            )
        if preview.get("blockers"):
            raise ConfigError(
                "Resolve the reported blockers and preview the manifest again."
            )
        return operator.call(
            endpoint,
            {
                **selection,
                "expected_revision": preview["expected_revision"],
                "preview_token": preview["preview_token"],
            },
        )
    if not device["commissioning"].get("receipt_id"):
        raise ConfigError(
            "Complete and record the commissioning run before approving this manifest."
        )
    if stage in {"approve-order", "approve-result"}:
        if "activities" in config:
            raise ConfigError(
                "Use preview-activities and approve-activities for an activity manifest."
            )
        direction = stage.removeprefix("approve-")
        approvals = []
        for mapping in config[direction + "_mappings"]:
            result = operator.call(
                "mappings/", {"device_id": ident, "direction": direction, **mapping}
            )
            approvals.append(
                {
                    "source_code": mapping["source_code"],
                    "id": result["id"],
                    "version": result["version"],
                }
            )
        return {"id": ident, "direction": direction, "approvals": approvals}
    if stage == "activate-simulation":
        return operator.call(f"devices/{ident}/activate/", {"level": "simulated"})
    raise ConfigError("Unknown commissioning action.")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "action",
        choices=[
            "check",
            "bind",
            "commission",
            "preview-activities",
            "approve-activities",
            "approve-order",
            "approve-result",
            "activate-simulation",
        ],
    )
    parser.add_argument("manifest", type=Path)
    parser.add_argument(
        "--labconnect", help="Lab Connect HTTPS origin (default: LABCONNECT_URL)"
    )
    parser.add_argument(
        "--operator", help="Local Lab Connect username (default: LABCONNECT_OPERATOR)"
    )
    parser.add_argument(
        "--password-file",
        type=Path,
        help="Read this operator's local password from a private file. Otherwise prompt.",
    )
    parser.add_argument(
        "--preview-file",
        type=Path,
        help="Reviewed JSON returned by preview-activities. Required for approve-activities.",
    )
    parser.add_argument("--receipt-id")
    parser.add_argument("--barcode")
    parser.add_argument("--connection-checked", action="store_true")
    args = parser.parse_args(argv)
    try:
        config = validate_site(json.loads(args.manifest.read_text()))
        if args.action == "check":
            print(
                f"Validated {config['profile']} for facility {config['facility_id']}."
            )
            return 0
        url = args.labconnect or os.getenv("LABCONNECT_URL")
        if not url:
            parser.error(
                "Set --labconnect or LABCONNECT_URL to this site's Lab Connect origin."
            )
        if args.action == "approve-activities" and not args.preview_file:
            parser.error(
                "Pass --preview-file with the reviewed preview before approving."
            )
        op = Operator(url, config["facility_id"])
        try:
            username = (
                args.operator
                or os.getenv("LABCONNECT_OPERATOR")
                or input("Lab Connect username: ").strip()
            )
            password = (
                args.password_file.read_text().rstrip("\r\n")
                if args.password_file
                else getpass.getpass("Lab Connect password: ")
            )
            op.sign_in(username, password)
            result = apply(
                op,
                config,
                args.action,
                barcode=args.barcode,
                receipt_id=args.receipt_id,
                connection_checked=args.connection_checked,
                preview=json.loads(args.preview_file.read_text())
                if args.preview_file
                else None,
            )
        finally:
            op.close()
        print(json.dumps(result))
        return 0
    except (
        OSError,
        ValueError,
        ValidationError,
        ProtocolError,
        ConfigError,
        requests.RequestException,
    ) as exc:
        # Validation and HTTP bodies may contain sensitive input. Emit only safe categories.
        print(
            str(exc)
            if isinstance(exc, ConfigError)
            else f"Invalid configuration or connection ({type(exc).__name__}).",
            file=sys.stderr,
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
