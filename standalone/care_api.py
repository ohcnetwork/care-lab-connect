"""The standalone bridge's only clinical transport: authenticated stock CARE HTTPS."""

import os
import threading
import time
from urllib.parse import quote, urlsplit
from uuid import UUID

import requests
from rest_framework.exceptions import APIException

from . import site

_SCAN_BLOCKED = object()


class CareUnavailable(APIException):
    status_code = 503
    default_detail = "CARE could not confirm the current clinical state. Check the connection and service account."


class CareWriteRejected(Exception):
    """A definitive validation/authorization response was received."""


def uuid_text(value):
    return str(UUID(str(value)))


def _slug(value):
    return quote(str(value), safe="")


def order_scope():
    try:
        values = site.current()
        scope = [("location", uuid_text(v)) for v in values["location_ids"]]
        scope.extend(("encounter", uuid_text(v)) for v in values["encounter_ids"])
    except (OSError, ValueError):
        raise CareUnavailable(
            "Check the configured CARE order locations and encounters."
        ) from None
    if not scope:
        raise CareUnavailable(
            "Configure a CARE location or encounter to discover orders for dispatch."
        )
    return scope


def order_in_scope(order):
    # Stock ServiceRequestViewSet lists by service_request.locations or the
    # exact encounter. Detail returns these associations as external UUIDs.
    locations = {_identity(location) for location in order.get("locations") or []}
    encounter = _identity(order.get("encounter"))
    return any(
        (key == "location" and value in locations)
        or (key == "encounter" and encounter == value)
        for key, value in order_scope()
    )


def _identity(item):
    return str(item.get("id", "")) if isinstance(item, dict) else ""


def api_origin(value):
    """The URL as a bare CARE origin, or "" when it is not one (HTTPS, or loopback HTTP)."""
    try:
        url = urlsplit((value or "").strip().rstrip("/"))
    except ValueError:
        return ""
    if (
        not url.hostname
        or url.username
        or url.password
        or url.query
        or url.fragment
        or url.path not in {"", "/"}
        or (
            url.scheme != "https"
            and not (
                url.scheme == "http"
                and url.hostname in {"localhost", "127.0.0.1", "::1"}
            )
        )
    ):
        return ""
    return f"{url.scheme}://{url.netloc}"


class Credentials:
    """Share token refresh across a process's request threads, keeping passwords off disk."""

    def __init__(self):
        self.lock = threading.Lock()
        self.access = ""
        self.refresh = ""
        self.retry_after = 0.0


class Care:
    def __init__(self, credentials=None):
        values = site.current()
        self.base = values["api_url"]
        if not api_origin(self.base):
            raise ValueError(
                "The CARE API URL must be an HTTPS origin. Loopback HTTP is available for development."
            )
        self.facility = uuid_text(values["facility_id"])
        alias = os.environ.get("CARE_FACILITY_ID")
        if values["source"] == "env" and alias and uuid_text(alias) != self.facility:
            raise CareUnavailable(
                "The CARE connection does not match the configured facility."
            )
        self.username = values["username"]
        self.session = requests.Session()
        self.session.trust_env = False
        self.session.verify = os.environ.get("CARE_CA_BUNDLE") or True
        self.credentials = credentials or Credentials()
        self.core = "facility/" + self.facility + "/"

    def _send(self, method, path, **options):
        try:
            return self.session.request(
                method,
                self.base + "/api/v1/" + path,
                timeout=(1.5, 4),
                allow_redirects=False,
                **options,
            )
        except requests.RequestException:
            raise CareUnavailable() from None

    def _authenticate(self, rejected=None):
        tokens = self.credentials
        with tokens.lock:
            if tokens.access and tokens.access != rejected:
                return tokens.access
            if time.monotonic() < tokens.retry_after:
                raise CareUnavailable()
            if tokens.refresh:
                response = self._send(
                    "POST", "auth/token/refresh/", json={"refresh": tokens.refresh}
                )
                if response.status_code == 200:
                    data = self._tokens(response)
                    tokens.access = data["access"]
                    tokens.refresh = data.get("refresh", tokens.refresh)
                    return tokens.access
                if response.status_code not in {400, 401, 403}:
                    raise CareUnavailable()
                tokens.refresh = ""
            try:
                password = site.password()
            except site.SecretUnreadable as exc:
                raise CareUnavailable(str(exc)) from None
            response = self._send(
                "POST",
                "auth/login/",
                json={"username": self.username, "password": password},
            )
            if response.status_code != 200:
                tokens.retry_after = time.monotonic() + 60
                raise CareUnavailable()
            data = self._tokens(response)
            if not data.get("refresh"):
                raise CareUnavailable()
            tokens.access, tokens.refresh = data["access"], data["refresh"]
            return tokens.access

    @staticmethod
    def _tokens(response):
        try:
            data = response.json()
            if (
                isinstance(data, dict)
                and isinstance(data.get("access"), str)
                and data["access"]
            ):
                return data
        except ValueError:
            pass
        raise CareUnavailable("CARE did not issue service account credentials.")

    def request(
        self,
        method,
        path,
        *,
        missing=False,
        scan=False,
        clinical_write=False,
        **options,
    ):
        access = self._authenticate()
        for attempt in range(2):
            response = self._send(
                method,
                path,
                headers={"Authorization": "Bearer " + access},
                **options,
            )
            if response.status_code != 401 or attempt:
                break
            access = self._authenticate(rejected=access)
        if missing and response.status_code == 404:
            return None
        if scan and response.status_code == 403:
            return _SCAN_BLOCKED
        if (
            scan
            and response.status_code == 400
            and "Multiple specimens found" in response.text
        ):
            return _SCAN_BLOCKED
        if not 200 <= response.status_code < 300:
            if clinical_write and 400 <= response.status_code < 500:
                raise CareWriteRejected()
            raise CareUnavailable()
        try:
            return response.json() if response.content else None
        except ValueError:
            raise CareUnavailable() from None

    def pages(self, path, **filters):
        offset = 0
        while True:
            page = self.request(
                "GET", path, params={**filters, "limit": 100, "offset": offset}
            )
            rows = page.get("results") if isinstance(page, dict) else None
            if not isinstance(rows, list):
                raise CareUnavailable()
            yield from rows
            offset += len(rows)
            if not rows or offset >= page.get("count", offset):
                return

    def order(self, order_id):
        result = self.request(
            "GET",
            self.core + "service_request/" + uuid_text(order_id) + "/",
            missing=True,
        )
        if result and (
            _identity(result) != uuid_text(order_id)
            or _identity((result.get("encounter") or {}).get("facility"))
            != self.facility
        ):
            return None
        return result

    def label(self, accession):
        if not isinstance(accession, str) or not 1 <= len(accession) <= 255:
            return "blocked", None
        if len(accession) < 5:
            # The stock endpoint schema requires at least five characters.
            return "absent", None
        tube = self.request(
            "POST",
            self.core + "specimen/retrieve_by_accession_identifier/",
            json={"accession_identifier": accession},
            missing=True,
            scan=True,
        )
        if tube is None:
            return "absent", None
        if tube is _SCAN_BLOCKED or tube.get("accession_identifier") != accession:
            return "blocked", None
        sr = tube.get("service_request") or {}
        if _identity((sr.get("encounter") or {}).get("facility")) != self.facility:
            return "blocked", None
        order = self.order(sr["id"])
        if not order:
            return "blocked", None
        same = [
            t
            for t in order.get("specimens") or []
            if t.get("accession_identifier") == accession
        ]
        if len(same) != 1 or _identity(same[0]) != _identity(tube):
            return "blocked", None
        return "found", (order, same[0])

    def tube(self, accession):
        return self.label(accession)[1]

    def orders_for_encounter(self, encounter):
        return list(
            self.pages(
                self.core + "service_request/",
                encounter=uuid_text(encounter),
                status="active",
                intent="order",
            )
        )

    def discovery(self, activity_slugs=None):
        if activity_slugs == []:
            return set()
        scope = order_scope()
        ids = set()
        for key, value in scope:
            for slug in (
                [None] if activity_slugs is None else sorted(set(activity_slugs))
            ):
                filters = {key: value, "status": "active", "intent": "order"}
                if slug:
                    filters["activity_definition"] = slug
                for order in self.pages(self.core + "service_request/", **filters):
                    if (
                        _identity((order.get("encounter") or {}).get("facility"))
                        == self.facility
                    ):
                        ids.add(uuid_text(order["id"]))
        return ids

    def activities(self, title=""):
        filters = {
            "status": "active",
            "classification": "laboratory",
            "kind": "service_request",
        }
        if title:
            filters["title"] = title
        return list(self.pages(self.core + "activity_definition/", **filters))

    def specimen_definition(self, slug):
        return self.request(
            "GET", self.core + "specimen_definition/" + _slug(slug) + "/", missing=True
        )

    def panel_by_slug(self, slug):
        return self.request(
            "GET", self.core + "activity_definition/" + _slug(slug) + "/", missing=True
        )

    def panel(self, order):
        linked = order.get("activity_definition")
        if not linked:
            return None
        panel = self.panel_by_slug(linked["slug"])
        return panel if panel and panel["id"] == linked["id"] else None

    def observation_definition(self, slug):
        return self.request(
            "GET", "observation_definition/" + _slug(slug) + "/", missing=True
        )

    def definitions(self, title=""):
        params = {"facility": self.facility}
        if title:
            params["title"] = title
        return [
            d
            for d in self.pages("observation_definition/", **params)
            if _identity(d.get("facility")) == self.facility
        ]

    def reports(self, patient, order):
        return list(
            self.pages(
                "patient/" + uuid_text(patient) + "/diagnostic_report/",
                service_request=uuid_text(order),
            )
        )

    def report(self, patient, report):
        detail = self.request(
            "GET",
            "patient/"
            + uuid_text(patient)
            + "/diagnostic_report/"
            + uuid_text(report)
            + "/",
            missing=True,
        )
        if not detail:
            return None
        encounter = detail.get("encounter") or {}
        if (
            _identity(detail) != uuid_text(report)
            or _identity(encounter.get("patient")) != uuid_text(patient)
            or _identity(encounter.get("facility")) != self.facility
        ):
            raise CareUnavailable()
        return detail

    def create_report(self, patient, body):
        return self.request(
            "POST",
            "patient/" + uuid_text(patient) + "/diagnostic_report/",
            json=body,
            clinical_write=True,
        )

    def add_observation(self, patient, report, body):
        return self.request(
            "POST",
            "patient/"
            + uuid_text(patient)
            + "/diagnostic_report/"
            + uuid_text(report)
            + "/upsert_observations/",
            json={"observations": [body]},
            clinical_write=True,
        )


_local = threading.local()
_credentials_lock = threading.Lock()
_credentials: dict[tuple, Credentials] = {}


def client():
    # A saved setup change (new URL, facility, account or password) starts a fresh login.
    values = site.current()
    signature = (
        values["facility_id"],
        values["api_url"],
        values["username"],
        values["version"],
        os.getpid(),
    ) + tuple(os.environ.get(k) for k in ("CARE_FACILITY_ID", "CARE_CA_BUNDLE"))
    if getattr(_local, "signature", None) != signature:
        with _credentials_lock:
            credentials = _credentials.setdefault(signature, Credentials())
        _local.care = Care(credentials)
        _local.signature = signature
    return _local.care
