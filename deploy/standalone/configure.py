"""Create a private production Compose environment using an existing CARE service account."""

import argparse
import getpass
import json
import os
import secrets
import tempfile
import urllib.error
import urllib.request
from collections import Counter
from pathlib import Path
from urllib.parse import urlencode, urlsplit
from uuid import UUID, uuid4


class SetupError(Exception):
    """An operator-facing error with no request payload or credentials."""


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def origin(label, raw):
    parts = urlsplit(raw.strip())
    local = parts.hostname in {"localhost", "127.0.0.1", "::1"}
    if (
        not parts.hostname
        or parts.username is not None
        or parts.password is not None
        or parts.path not in {"", "/"}
        or parts.query
        or parts.fragment
        or not (parts.scheme == "https" or (local and parts.scheme == "http"))
    ):
        raise SetupError(
            f"Enter the {label} address like https://care.example.org: starting with "
            "https:// and with nothing after the name, not even /api."
        )
    try:
        _ = parts.port
    except ValueError:
        raise SetupError(f"Invalid port for {label}.") from None
    return f"{parts.scheme}://{parts.netloc}"


def ask_origin(label):
    while True:
        try:
            return origin(label, input(f"{label} address: "))
        except SetupError as exc:
            print(exc)


def clean(value):
    if (
        not isinstance(value, str)
        or not value
        or any(ord(c) < 32 or ord(c) == 127 for c in value)
    ):
        raise SetupError(
            "The configuration contains an empty value or a control character."
        )
    return value


class Stock:
    def __init__(self, address):
        self.address = address
        self.client = urllib.request.build_opener(NoRedirect())
        self.token = ""

    def request(self, route, *, query=None, body=None):
        url = self.address + "/api/v1/" + route
        if query:
            url += "?" + urlencode(query)
        headers = {"Accept": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        if body is not None:
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(
            url,
            headers=headers,
            data=json.dumps(body).encode() if body is not None else None,
        )
        try:
            with self.client.open(request, timeout=12) as response:
                return json.load(response)
        except urllib.error.HTTPError as exc:
            raise SetupError(
                f"CARE returned HTTP {exc.code} for {route}. Check the CARE API address, and the service account’s username, password and role."
            ) from None
        except (OSError, ValueError) as exc:
            raise SetupError(
                f"Could not read {route} from CARE ({type(exc).__name__}). Check connectivity and certificate trust."
            ) from None

    def locations(self, facility):
        values: list[dict] = []
        offset = 0
        while True:
            page = self.request(
                f"facility/{facility}/location/",
                query={"status": "active", "limit": 100, "offset": offset},
            )
            rows = page["results"]
            values.extend(row for row in rows if row.get("status") == "active")
            offset += len(rows)
            if not rows or offset >= page["count"]:
                return values


def select(rows, label, multiple=False):
    entries = sorted(
        ((str(UUID(row["id"])), clean(row["name"])) for row in rows),
        key=lambda r: (r[1].casefold(), r[0]),
    )
    if not entries:
        raise SetupError(
            f"No accessible {label}. Check the service account’s facility membership and role."
        )
    if len(entries) == 1:
        print(f"{label.capitalize()}: {entries[0][1]}")
        return entries
    name_counts = Counter(name.casefold() for _, name in entries)
    for i, (key, name) in enumerate(entries, 1):
        # CARE allows the same display name in different parts of a facility.
        description = name if name_counts[name.casefold()] == 1 else f"{name} ({key})"
        print(f"  {i}. {description}")
    prompt = f"Select {label} by number" + (" (comma-separated)" if multiple else "")
    while True:
        raw = input(prompt + ": ").split(",")
        if all(i.strip().isdecimal() for i in raw) and (multiple or len(raw) == 1):
            indices = sorted({int(i) for i in raw})
            if indices[0] >= 1 and indices[-1] <= len(entries):
                return [entries[i - 1] for i in indices]
        print("Choose from the displayed numbers.")


def settings(lab, care, web, username, password, facility, locations):
    db_password = secrets.token_hex(32)
    return {
        "LABCONNECT_POSTGRES_PASSWORD": db_password,
        "LABCONNECT_DATABASE_URL": f"postgresql://labconnect:{db_password}@db:5432/labconnect",
        "LABCONNECT_SECRET_KEY": secrets.token_hex(48),
        "LABCONNECT_TENANT": str(uuid4()),
        "LABCONNECT_FACILITY_ID": facility[0],
        "LABCONNECT_FACILITY_NAME": facility[1],
        "CARE_API_URL": care,
        "CARE_WEB_URL": web,
        "CARE_SERVICE_USERNAME": username,
        "CARE_SERVICE_PASSWORD": password,
        "CARE_LOCATION_IDS": ",".join(key for key, _ in locations),
        "LABCONNECT_ALLOWED_HOSTS": urlsplit(lab).hostname,
        "LABCONNECT_TRUSTED_ORIGINS": lab,
        "LABCONNECT_TRUST_PROXY": "true",
        "LABCONNECT_DEMO": "false",
    }


def write_private(destination, values):
    # Compose interprets backslash, quotes and dollar signs inside double-quoted values.
    def quoted(value):
        return (
            '"'
            + clean(value).replace("\\", "\\\\").replace('"', '\\"').replace("$", "$$")
            + '"'
        )

    contents = "".join(f"{name}={quoted(value)}\n" for name, value in values.items())
    # Hard-link a complete private file without replacing a concurrent installation.
    with tempfile.NamedTemporaryFile(
        "w", dir=destination.parent, encoding="utf-8"
    ) as tmp:
        tmp.write(contents)
        tmp.flush()
        os.fsync(tmp.fileno())
        os.link(tmp.name, destination)


def configure(destination, url=None):
    if destination.exists() or destination.is_symlink():
        raise SetupError(
            "The destination already exists. Update the existing deployment file in place to keep its database and credentials."
        )
    if not destination.parent.is_dir():
        raise SetupError(
            "Choose an existing private directory for the configuration file."
        )
    lab = origin("Lab Connect", url) if url else ask_origin("Lab Connect")
    care = ask_origin("CARE API")
    web = ask_origin("CARE website")
    if urlsplit(lab).hostname == urlsplit(web).hostname:
        raise SetupError(
            "Use a separate hostname for the Lab Connect console and the CARE staff website."
        )
    user = clean(input("CARE service account username: ").strip())
    password = clean(getpass.getpass("CARE service account password: "))
    api = Stock(care)
    api.token = api.request(
        "auth/login/", body={"username": user, "password": password}
    )["access"]
    principal = api.request("users/getcurrentuser/")
    if not principal.get("is_service_account") or principal.get("is_superuser"):
        raise SetupError(
            "Use a facility-scoped CARE service account for this installation."
        )
    facility = select(principal["facilities"], "facility")[0]
    core = f"facility/{facility[0]}/"
    site = api.request(core)
    if str(UUID(site["id"])) != facility[0]:
        raise SetupError(
            "CARE returned a different facility. Check the configured origin."
        )
    missing = {
        "can_list_facility_locations",
        "can_read_service_request",
        "can_read_activity_definition",
        "can_read_specimen_definition",
        "can_read_specimen",
        "can_read_observation_definition",
        "can_read_diagnostic_report",
        "can_write_diagnostic_report",
        "can_view_clinical_data",
    }.difference(site["permissions"])
    if missing:
        raise SetupError(
            "Add these grants to the CARE service account’s facility role: "
            + ", ".join(sorted(missing))
        )
    locations = select(api.locations(facility[0]), "order locations", multiple=True)
    for loc, _ in locations:
        api.request(
            core + "service_request/",
            query={"location": loc, "status": "active", "intent": "order", "limit": 1},
        )
    for route, query in [
        (core + "activity_definition/", {}),
        (core + "specimen_definition/", {}),
        ("observation_definition/", {"facility": facility[0]}),
    ]:
        api.request(route, query={**query, "limit": 1})
    write_private(
        destination, settings(lab, care, web, user, password, facility, locations)
    )
    print(
        f"Saved {destination}. The service account can read the selected worklists and CARE catalogs."
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "output", type=Path, help="new environment file in a private directory"
    )
    parser.add_argument("--url", help="the Lab Connect address, instead of asking")
    args = parser.parse_args()
    try:
        configure(args.output, args.url)
    except (SetupError, OSError, EOFError, KeyboardInterrupt) as exc:
        raise SystemExit(str(exc) or "Setup interrupted.") from None
    except (KeyError, TypeError, ValueError):
        raise SystemExit(
            "CARE returned an unexpected response. Check the API version and facility data."
        ) from None
