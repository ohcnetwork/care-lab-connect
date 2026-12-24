"""The standalone bridge's only clinical transport: authenticated stock CARE HTTPS."""

import logging
import os
import re
import threading
import time
from pathlib import Path
from urllib.parse import quote, urlsplit
from uuid import UUID

import requests
from django.conf import settings
from rest_framework.exceptions import APIException

_SCAN_BLOCKED = object()
_SCAN_MULTIPLE = object()
log = logging.getLogger(__name__)
# NAT and Docker Desktop can drop an idle keep-alive socket without telling either end;
# reusing one then hangs until the read timeout. Reconnect after this many idle seconds.
IDLE_RECONNECT = 30
LOGIN_RETRY = 60
_UUID = re.compile(r"[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}")
# Why a sample ID did not resolve to one specimen on a readable order in this facility.
LOOKUP = {
    "absent": "CARE has no specimen with this sample ID. Check the ID on the tube, and that the sample was collected in CARE.",
    "short": "CARE needs sample IDs of at least 5 characters. Check the sample ID the analyzer sent.",
    "multiple": "Several specimens in CARE share this sample ID and none is on an order Lab Connect can see. Give each tube its own sample ID in CARE.",
    "refused": "The sample is in CARE but the Lab Connect service account can't read it. Add the lab's organisation to the patient's encounter, or put the order's location under the lab's organisation.",
    "other_facility": "This sample ID belongs to a specimen at another CARE facility.",
    "order_unreadable": "CARE found the specimen but Lab Connect can't read its order. Check the order still exists and the service account can read it.",
    "mismatch": "CARE's specimen for this sample ID is not on its order exactly once. Check the specimen and order in CARE.",
    "blocked": "The sample ID is empty or too long, or CARE returned a different specimen. Check the sample ID the analyzer sent.",
}
# Statuses that do not prove the sample is absent, so earlier work is kept.
UNCONFIRMED = {"blocked", "refused", "other_facility", "order_unreadable", "mismatch"}


def _unavailable(reason, method, path, detail, kind=None):
    # IDs are masked so the log carries no order, patient or encounter identifiers.
    log.warning("CARE %s %s: %s", method, _UUID.sub("{id}", path), reason)
    return (kind or CareUnavailable)(detail)


def _token_rejected(response):
    # CARE's JWT auth sets no WWW-Authenticate header, so DRF answers an expired token with 403.
    if response.status_code != 403:
        return response.status_code == 401
    try:
        body = response.json()
    except ValueError:
        return False
    return isinstance(body, dict) and body.get("code") == "token_not_valid"


def cause(error):
    """An operator-readable cause for a failure, without patient data."""
    return (
        str(error.detail) if isinstance(error, APIException) else type(error).__name__
    )


class CareUnavailable(APIException):
    status_code = 503
    default_detail = "CARE could not confirm the current clinical state. Check the connection and service account."


class CareRefused(CareUnavailable):
    """CARE answered 403: the service account lacks access to this record."""


class CareDown(CareUnavailable):
    """CARE timed out, was unreachable, or answered 429 or 5xx."""


# Who sends a 403 (CARE's permission check or a proxy page) shows in its headers and body.
REFUSAL_LOG_SECONDS = 600
_refusals_logged: dict = {}
_SAMPLE_LIKE = re.compile(r"\b(?=[A-Za-z_-]*\d)[\w-]{5,}\b")


def _log_refusal(method, path, response):
    where = (method, _UUID.sub("{id}", path))
    now = time.monotonic()
    if now - _refusals_logged.get(where, -REFUSAL_LOG_SECONDS) < REFUSAL_LOG_SECONDS:
        return
    _refusals_logged[where] = now
    body = _SAMPLE_LIKE.sub("{n}", _UUID.sub("{id}", response.text[:400]))[:150]
    log.warning(
        "CARE %s %s answered 403: server=%r via=%r content-type=%r body=%r",
        *where,
        response.headers.get("server"),
        response.headers.get("via"),
        response.headers.get("content-type"),
        body,
    )


class CareWriteRejected(Exception):
    """A definitive validation/authorization response was received."""


def uuid_text(value):
    return str(UUID(str(value)))


def _slug(value):
    return quote(str(value), safe="")


def _config_ids(key):
    raw = os.environ.get(key, "")
    if path := os.environ.get(key + "_FILE"):
        raw = Path(path).read_text().strip()
    return [uuid_text(x.strip()) for x in raw.split(",") if x.strip()]


def scope_ids():
    """Saved order locations and encounters; the env values until an operator saves."""
    from .models import OrderScope
    from .operators import tenant

    stored = OrderScope.objects.filter(
        tenant=tenant(), facility_id=uuid_text(settings.LABCONNECT_FACILITY_ID)
    ).first()
    if stored:
        return stored.locations, stored.encounters
    return _config_ids("CARE_LOCATION_IDS"), _config_ids("CARE_ENCOUNTER_IDS")


def order_scope():
    try:
        locations, encounters = scope_ids()
        scope = [("location", value) for value in locations]
        scope.extend(("encounter", value) for value in encounters)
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


class Credentials:
    """Share token refresh across a process's request threads, keeping passwords off disk."""

    def __init__(self):
        self.lock = threading.Lock()
        self.access = ""
        self.refresh = ""
        self.retry_after = 0.0


class Care:
    def __init__(self, credentials=None):
        self.base = os.environ["CARE_API_URL"].rstrip("/")
        url = urlsplit(self.base)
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
            raise ValueError(
                "CARE_API_URL must be an HTTPS origin. Loopback HTTP is available for development."
            )
        self.facility = uuid_text(settings.LABCONNECT_FACILITY_ID)
        alias = os.environ.get("CARE_FACILITY_ID")
        if alias and uuid_text(alias) != self.facility:
            raise CareUnavailable(
                "The CARE connection does not match the configured facility."
            )
        self.username = os.environ["CARE_SERVICE_USERNAME"]
        self.session = requests.Session()
        self.session.trust_env = False
        self.session.verify = os.environ.get("CARE_CA_BUNDLE") or True
        self.credentials = credentials or Credentials()
        self.core = "facility/" + self.facility + "/"
        self.last_used = 0.0

    def _send(self, method, path, **options):
        if time.monotonic() - self.last_used > IDLE_RECONNECT:
            self.session.close()  # drops pooled sockets; the session stays usable
        try:
            return self.session.request(
                method,
                self.base + "/api/v1/" + path,
                timeout=(1.5, 4),
                allow_redirects=False,
                **options,
            )
        except requests.Timeout:
            raise _unavailable(
                "timed out",
                method,
                path,
                "CARE did not answer within 4 seconds. Try again. If it keeps happening, check this PC's internet connection.",
                CareDown,
            ) from None
        except requests.RequestException as error:
            raise _unavailable(
                type(error).__name__,
                method,
                path,
                "Lab Connect could not reach CARE. Check this PC's internet connection.",
                CareDown,
            ) from None
        finally:
            self.last_used = time.monotonic()

    def _authenticate(self, rejected=None):
        tokens = self.credentials
        with tokens.lock:
            if tokens.access and tokens.access != rejected:
                return tokens.access
            if (wait := tokens.retry_after - time.monotonic()) > 0:
                raise CareUnavailable(
                    "CARE refused the service account's username or password. "
                    f"Fix them in labconnect.env and restart Lab Connect. Next try in {wait:.0f} s."
                )
            if tokens.refresh:
                response = self._send(
                    "POST", "auth/token/refresh/", json={"refresh": tokens.refresh}
                )
                if response.status_code == 200:
                    data = self._tokens(response)
                    tokens.access = data["access"]
                    tokens.refresh = data.get("refresh", tokens.refresh)
                    return tokens.access
                if response.status_code == 403:
                    _log_refusal("POST", "auth/token/refresh/", response)
                if response.status_code not in {400, 401, 403}:
                    raise _unavailable(
                        f"HTTP {response.status_code}",
                        "POST",
                        "auth/token/refresh/",
                        f"CARE could not renew the service account's sign-in (HTTP {response.status_code}). Try again.",
                    )
                tokens.refresh = ""
            if password_file := os.environ.get("CARE_SERVICE_PASSWORD_FILE"):
                password = Path(password_file).read_text().rstrip("\r\n")
            else:
                password = os.environ["CARE_SERVICE_PASSWORD"]
            response = self._send(
                "POST",
                "auth/login/",
                json={"username": self.username, "password": password},
            )
            if response.status_code == 403:
                _log_refusal("POST", "auth/login/", response)
            if response.status_code in {400, 401, 403}:
                # Only a rejected password waits, so a CARE hiccup is retried on the next click.
                tokens.retry_after = time.monotonic() + LOGIN_RETRY
                raise _unavailable(
                    f"HTTP {response.status_code}",
                    "POST",
                    "auth/login/",
                    "CARE refused the service account's username or password. Fix them in labconnect.env and restart Lab Connect.",
                )
            if response.status_code != 200:
                raise _unavailable(
                    f"HTTP {response.status_code}",
                    "POST",
                    "auth/login/",
                    f"CARE could not sign in the service account (HTTP {response.status_code}). Try again.",
                )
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
            if attempt or not _token_rejected(response):
                break
            access = self._authenticate(rejected=access)
        if missing and response.status_code == 404:
            return None
        if response.status_code == 403:
            _log_refusal(method, path, response)
        if scan and response.status_code == 403:
            return _SCAN_BLOCKED
        if (
            scan
            and response.status_code == 400
            and "Multiple specimens found" in response.text
        ):
            return _SCAN_MULTIPLE
        if not 200 <= response.status_code < 300:
            if clinical_write and 400 <= response.status_code < 500:
                log.warning(
                    "CARE %s %s: HTTP %s, write rejected",
                    method,
                    _UUID.sub("{id}", path),
                    response.status_code,
                )
                raise CareWriteRejected()
            status = response.status_code
            raise _unavailable(
                f"HTTP {status}",
                method,
                path,
                f"CARE refused access (HTTP {status}). Check the service account's role in this facility."
                if status in {401, 403}
                else f"CARE answered HTTP {status}. Try again. If it keeps happening, check CARE.",
                CareRefused
                if status == 403
                else CareDown
                if status == 429 or status >= 500
                else None,
            )
        try:
            return response.json() if response.content else None
        except ValueError:
            raise _unavailable(
                "unreadable JSON", method, path, CareUnavailable.default_detail
            ) from None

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
        """("found", (order, tube)), or a LOOKUP status and None."""
        if not isinstance(accession, str) or not 1 <= len(accession) <= 255:
            return _unresolved("blocked", "not sent")
        if len(accession) < 5:
            # The stock endpoint schema requires at least five characters.
            return _unresolved("short", "not sent")
        tube = self.request(
            "POST",
            self.core + "specimen/retrieve_by_accession_identifier/",
            json={"accession_identifier": accession},
            missing=True,
            scan=True,
        )
        if tube is None:
            return _unresolved("absent", 404)
        if tube is _SCAN_MULTIPLE:
            # Shared sample IDs are supported; the caller reports any problem.
            return "multiple", None
        if tube is _SCAN_BLOCKED:
            return _unresolved("refused", 403)
        if tube.get("accession_identifier") != accession:
            return _unresolved("blocked", 200)
        sr = tube.get("service_request") or {}
        if _identity((sr.get("encounter") or {}).get("facility")) != self.facility:
            return _unresolved("other_facility", 200)
        try:
            order = self.order(sr["id"])
        except CareRefused:
            return _unresolved("order_unreadable", 403)
        if not order:
            return _unresolved("order_unreadable", 404)
        same = [
            t
            for t in order.get("specimens") or []
            if t.get("accession_identifier") == accession
        ]
        if len(same) != 1 or _identity(same[0]) != _identity(tube):
            return _unresolved("mismatch", 200)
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

    def orders_for_patient(self, patient):
        """One patient's active orders in the saved order scope. Listing by
        location needs only the lab's own access, unlike listing by encounter."""
        rows = {}
        for key, value in order_scope():
            for order in self.pages(
                self.core + "service_request/",
                **{key: value},
                patient=uuid_text(patient),
                status="active",
                intent="order",
            ):
                rows[order["id"]] = order
        return list(rows.values())

    def discovery(self, activity_slugs=None):
        """Active order IDs in scope, each with its list row's modified_date and status."""
        if activity_slugs == []:
            return {}
        scope = order_scope()
        rows = {}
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
                        rows[uuid_text(order["id"])] = (
                            f"{order.get('modified_date')} {order.get('status')}"
                        )
        return rows

    def locations(self):
        return list(self.pages(self.core + "location/", status="active"))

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

    def write_observations(self, patient, report, observations):
        """Post a result's values in one upsert. When CARE refuses one value it raises
        CareWriteRejected, and keeps the values it saved before that one."""
        return self.request(
            "POST",
            "patient/"
            + uuid_text(patient)
            + "/diagnostic_report/"
            + uuid_text(report)
            + "/upsert_observations/",
            json={"observations": observations},
            clinical_write=True,
        )


def _unresolved(status, http):
    log.warning("CARE sample ID lookup: %s (HTTP %s)", status, http)
    return status, None


_local = threading.local()
_credentials_lock = threading.Lock()
_credentials: dict[tuple, Credentials] = {}


def client():
    signature = (uuid_text(settings.LABCONNECT_FACILITY_ID), os.getpid()) + tuple(
        os.environ.get(k)
        for k in (
            "CARE_API_URL",
            "CARE_FACILITY_ID",
            "CARE_SERVICE_USERNAME",
            "CARE_CA_BUNDLE",
        )
    )
    if getattr(_local, "signature", None) != signature:
        with _credentials_lock:
            credentials = _credentials.setdefault(signature, Credentials())
        _local.care = Care(credentials)
        _local.signature = signature
    return _local.care
