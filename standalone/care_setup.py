"""Set up the CARE side from one admin sign-in: a role, a service account and its facility membership.

The admin's password and token are never stored. Only the service account's own credentials are
saved (see CareConnection). Routes are CARE's stock API at the pinned revision:
users/ (is_service_account), role/ (superuser only), facility/{f}/organizations/{root}/users/
and password_change/.
"""

import os
import secrets
import string

import requests

from .care_api import api_origin

ROLE_NAME = "Lab Connect integration"
# The service account's whole access. Location listing is only used by this page.
PERMISSIONS = (
    "can_list_facility_locations",
    "can_read_activity_definition",
    "can_read_specimen_definition",
    "can_read_observation_definition",
    "can_read_service_request",
    "can_read_specimen",
    "can_view_clinical_data",
    "can_read_diagnostic_report",
    "can_write_diagnostic_report",
)


class SetupFailed(Exception):
    """A step failed; the message is safe to show on the setup page."""


def new_password():
    # Letters, digits and symbols so CARE's password validators always accept it.
    alphabet = string.ascii_letters + string.digits
    return (
        "Lc9!"
        + "".join(secrets.choice(alphabet) for _ in range(28))
        + secrets.choice("@#%")
    )


def _reason(response):
    try:
        data = response.json()
    except ValueError:
        return f"HTTP {response.status_code}"
    if isinstance(data, dict):
        if isinstance(data.get("errors"), list):
            return "; ".join(
                str(e.get("msg", e)) if isinstance(e, dict) else str(e)
                for e in data["errors"]
            )[:300]
        for key in ("detail", "error", "message"):
            if data.get(key):
                return str(data[key])[:300]
        return "; ".join(f"{k}: {v}" for k, v in data.items())[:300]
    return str(data)[:300]


class Care:
    """A short-lived CARE session for setup, as the admin or as the service account."""

    def __init__(self, api_url, token=""):
        self.base = api_origin(api_url)
        if not self.base:
            raise SetupFailed(
                "Enter the CARE API address, for example https://care-api.example.org."
            )
        self.token = token
        self.http = requests.Session()
        self.http.trust_env = False
        self.http.verify = os.environ.get("CARE_CA_BUNDLE") or True

    def call(self, method, path, *, ok=(200, 201), **options):
        headers = {"Accept": "application/json"}
        if self.token:
            headers["Authorization"] = "Bearer " + self.token
        try:
            response = self.http.request(
                method,
                self.base + "/api/v1/" + path,
                headers=headers,
                timeout=(3, 15),
                allow_redirects=False,
                **options,
            )
        except requests.RequestException:
            raise SetupFailed(
                f"Could not reach CARE at {self.base}. Check the address and this server's network."
            ) from None
        if response.status_code not in ok:
            raise SetupFailed(f"CARE refused {path}: {_reason(response)}")
        return response.json() if response.content else {}

    def sign_in(self, username, password):
        try:
            data = self.call(
                "POST",
                "auth/login/",
                json={"username": username, "password": password},
            )
        except SetupFailed as exc:
            if str(exc).startswith("Could not reach"):
                raise
            raise SetupFailed(
                "CARE did not accept that username and password."
            ) from None
        self.token = data.get("access", "")
        if not self.token:
            raise SetupFailed("CARE did not return a session for that account.")
        return self.call("GET", "users/getcurrentuser/")

    def facilities(self, name=""):
        query = {"limit": 50, **({"name": name} if name else {})}
        rows = self.call("GET", "facility/", params=query).get("results", [])
        return sorted(
            ({"id": str(r["id"]), "name": str(r.get("name", ""))} for r in rows),
            key=lambda r: r["name"].casefold(),
        )

    def facility(self, facility_id):
        return self.call("GET", f"facility/{facility_id}/")

    def locations(self, facility_id):
        rows, offset = [], 0
        while True:
            page = self.call(
                "GET",
                f"facility/{facility_id}/location/",
                params={"status": "active", "limit": 100, "offset": offset},
            )
            batch = page.get("results", [])
            rows += [
                {"id": str(r["id"]), "name": str(r.get("name", ""))}
                for r in batch
                if r.get("status", "active") == "active"
            ]
            offset += len(batch)
            if not batch or offset >= page.get("count", offset):
                return sorted(rows, key=lambda r: r["name"].casefold())

    # --- admin-only steps -------------------------------------------------------------

    def ensure_role(self, principal):
        found = [
            r
            for r in self.call("GET", "role/", params={"name": ROLE_NAME}).get(
                "results", []
            )
            if r.get("name", "").casefold() == ROLE_NAME.casefold()
        ]
        if found:
            role = found[0]
            have = {p.get("slug") for p in role.get("permissions", [])}
            if set(PERMISSIONS) <= have:
                return str(role["id"])
            if not principal.get("is_superuser"):
                raise SetupFailed(
                    f"The CARE role “{ROLE_NAME}” is missing permissions. Sign in as a CARE superuser once to update it."
                )
            self.call(
                "PUT",
                f"role/{role['id']}/",
                json={**_role_body(), "name": role["name"]},
            )
            return str(role["id"])
        if not principal.get("is_superuser"):
            raise SetupFailed(
                f"The CARE role “{ROLE_NAME}” does not exist yet. Sign in as a CARE superuser once to create it."
            )
        return str(self.call("POST", "role/", json=_role_body())["id"])

    def create_account(self):
        """A new service account; returns (username, password, account id)."""
        password = new_password()
        for attempt in range(3):
            username = "labconnect-" + secrets.token_hex(4)
            digits = "".join(secrets.choice("0123456789") for _ in range(8))
            try:
                account = self.call(
                    "POST",
                    "users/",
                    json={
                        "username": username,
                        "password": password,
                        "first_name": "Lab Connect",
                        "last_name": "Service",
                        "email": f"{username}@labconnect.invalid",
                        "gender": "non_binary",
                        # CARE requires a unique phone number; nobody calls this one.
                        "phone_number": "+9190" + digits,
                        "role_orgs": [],
                        "is_service_account": True,
                    },
                )
            except SetupFailed as exc:
                if attempt < 2 and "already exists" in str(exc):
                    continue  # a random username or number was taken
                raise
            return username, password, str(account["id"])
        raise SetupFailed("Could not create the CARE service account. Try again.")

    def link(self, facility_id, account_id, role_id):
        roots = self.call(
            "GET",
            f"facility/{facility_id}/organizations/",
            params={"org_type": "root", "limit": 5},
        ).get("results", [])
        if not roots:
            raise SetupFailed("CARE did not return this facility's root organization.")
        result = self.call(
            "POST",
            f"facility/{facility_id}/organizations/{roots[0]['id']}/users/",
            ok=(200, 201, 400),
            json={"user": account_id, "role": role_id},
        )
        text = str(result)
        if "id" not in result and "already exists" not in text:
            raise SetupFailed(
                f"CARE did not add the account to the facility: {text[:300]}"
            )

    # --- service-account steps --------------------------------------------------------

    def missing(self, facility_id):
        """Permissions the signed-in account still lacks at the facility."""
        granted = set(self.facility(facility_id).get("permissions", []))
        return sorted(set(PERMISSIONS) - granted)

    def change_password(self, old, new):
        self.call(
            "PUT",
            "password_change/",
            json={"old_password": old, "new_password": new},
        )


def _role_body():
    return {
        "name": ROLE_NAME,
        "description": "Service account role for CARE Lab Connect: reads lab orders and catalogs, writes preliminary results.",
        "contexts": ["FACILITY"],
        "permissions": list(PERMISSIONS),
    }
