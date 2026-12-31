"""Version 1 JSON boundary. Disallow accidental scope fields and unknown versions."""

import base64
import binascii
import re
from ipaddress import ip_address
from urllib.parse import urlsplit

from rest_framework import serializers as s

# A program on the lab PC's own drive, so the gateway never opens a network path.
PROGRAM = re.compile(r'[A-Z]:\\[^<>:"/|?*\x00-\x1f]{1,240}\.exe', re.IGNORECASE)


class Input(s.Serializer):
    contract_version = s.IntegerField(min_value=1, max_value=1, required=False)

    def to_internal_value(self, data):
        if not isinstance(data, dict) or set(data) - set(self.fields):
            raise s.ValidationError(
                {"non_field_errors": ["Unsupported fields or invalid request shape."]}
            )
        return super().to_internal_value(data)


class Wire(s.CharField):
    def __init__(self, **kwargs):
        super().__init__(max_length=1_500_000, trim_whitespace=False, **kwargs)

    def to_internal_value(self, data):
        value = super().to_internal_value(data)
        try:
            return base64.b64decode(value, validate=True)
        except (ValueError, binascii.Error) as exc:
            raise s.ValidationError("Expected base64-encoded wire data.") from exc


class Enrollment(Input):
    credential = s.CharField(max_length=256)


class Heartbeat(s.Serializer):
    id = s.UUIDField()
    connected = s.BooleanField(required=False)
    last_message_at = s.DateTimeField(required=False, allow_null=True)
    queue_depth = s.IntegerField(min_value=0, required=False)
    oldest_pending_at = s.DateTimeField(required=False, allow_null=True)
    last_error = s.RegexField(r"^[a-z0-9_. -]{0,96}$", allow_blank=True, required=False)
    listening = s.BooleanField(required=False)
    refused_peer = s.IPAddressField(required=False)
    max_response_ms = s.IntegerField(min_value=0, max_value=600000, required=False)
    program = s.ChoiceField(["running", "closed", "missing"], required=False)


class ConfigInput(Input):
    devices = s.ListField(child=Heartbeat(), required=False, max_length=128)


class EdgeDevice(Input):
    device_id = s.UUIDField()


class QueryInput(EdgeDevice):
    wire_b64 = Wire()


class AttemptInput(EdgeDevice):
    attempt_id = s.UUIDField()


class Transmission(s.Serializer):
    byte_count = s.IntegerField(min_value=0)
    expected_bytes = s.IntegerField(min_value=1)
    ack_class = s.ChoiceField(["partial_write", "no_ack", "invalid_ack", "complete"])


class OutcomeInput(AttemptInput):
    transmission = Transmission(required=False)
    outcome = s.ChoiceField(["acknowledged", "rejected", "unknown", "sent"])
    response_b64 = Wire(required=False, allow_blank=True)


class CaptureInstant(s.DateTimeField):
    def to_internal_value(self, value):
        if not isinstance(value, str) or not re.search(r"(Z|[+-]\d{2}:\d{2})$", value):
            raise s.ValidationError(
                "The capture timestamp must include its UTC offset."
            )
        return super().to_internal_value(value)


class ReceiptInput(EdgeDevice):
    edge_id = s.UUIDField()
    profile = s.CharField(max_length=64)
    digest = s.RegexField(r"^[0-9a-f]{64}$")
    captured_at = CaptureInstant()
    wire_b64 = Wire()
    metadata = s.DictField(required=False)


class ReceiptStatus(EdgeDevice):
    receipt_id = s.UUIDField()


class GatewayName(Input):
    name = s.CharField(max_length=120)


class DeviceInput(Input):
    gateway_id = s.UUIDField()
    name = s.CharField(max_length=120)
    profile = s.CharField(max_length=64)
    mode = s.ChoiceField(["query", "push", "results"])
    capabilities = s.ListField(
        child=s.ChoiceField(["query", "push", "results"]), max_length=3
    )
    connection = s.DictField()

    def validate(self, attrs):
        from .protocol import ProtocolError, get_profile

        try:
            profile = get_profile(attrs["profile"])
        except (ProtocolError, KeyError, ValueError) as exc:
            raise s.ValidationError("Unknown profile revision.") from exc
        caps = attrs["capabilities"]
        if (
            "results" not in caps
            or attrs["mode"] not in caps
            or len(set(caps)) != len(caps)
            or any(not profile["capabilities"][c]["supported"] for c in caps)
        ):
            raise s.ValidationError(
                "Directions are incompatible with this profile and mode."
            )
        con = attrs["connection"]
        if profile["transport"] not in {"serial-astm", "tcp-mllp", "tcp-astm"}:
            raise s.ValidationError(
                "The gateway cannot carry this profile's transport yet."
            )
        if profile["transport"] == "serial-astm":
            if (
                set(con) != {"transport", "port", "baud"}
                or con["transport"] != "astm-serial"
                or con["baud"] != 9600
                or not isinstance(con["port"], str)
                or not con["port"]
            ):
                raise s.ValidationError("Configure a named serial port at 9600 baud.")
        else:
            required = {"listen", "peer_ip", "transport"} | (
                {"push_address"} if "push" in caps else set()
            )
            if (
                not required.issubset(con)
                or set(con)
                - {"listen", "peer_ip", "transport", "push_address", "program"}
                or con["transport"]
                != {"tcp-mllp": "mllp", "tcp-astm": "astm-tcp"}[profile["transport"]]
            ):
                raise s.ValidationError(
                    "Check MLLP listener, peer address and push destination."
                )
            if "program" in con and not (
                isinstance(con["program"], str) and PROGRAM.fullmatch(con["program"])
            ):
                raise s.ValidationError(
                    "The program path must be the full path on the lab PC and end in "
                    ".exe, for example C:\\AutoChem\\AutoChem.exe."
                )
            try:
                ip_address(con["peer_ip"])
            except ValueError as exc:
                raise s.ValidationError(
                    "The analyzer IP address must be four numbers with dots, for "
                    "example 192.168.0.103. Check for a missing or extra digit."
                ) from exc
            try:
                for key in set(con) & {"listen", "push_address"}:
                    url = urlsplit("//" + con[key])
                    if (
                        not url.hostname
                        or not url.port
                        or url.username
                        or url.password
                        or url.path
                        or url.query
                        or url.fragment
                    ):
                        raise ValueError
                    if key == "push_address" and ip_address(url.hostname) != ip_address(
                        con["peer_ip"]
                    ):
                        raise ValueError
            except (TypeError, ValueError) as exc:
                raise s.ValidationError(
                    "Enter an address, a colon and a port, for example 0.0.0.0:2575. "
                    "Orders can only be sent to the analyzer’s own IP address."
                    if "push_address" in con
                    else "Listen on needs an address, a colon and a port, for example 0.0.0.0:2575."
                ) from exc
        return attrs


class CommissionInput(Input):
    barcode = s.CharField(max_length=180, trim_whitespace=False)
    receipt_id = s.UUIDField()
    connection_ok = s.BooleanField()


class TestCopyInput(Input):
    sample_id = s.RegexField(
        r"^[a-zA-Z0-9_.:/-]{5,96}$",
        error_messages={
            "invalid": "Type the CARE test sample ID: at least 5 letters or digits."
        },
    )


class ActivateInput(Input):
    level = s.ChoiceField(["simulated", "bench_verified"])
    evidence = s.DictField(required=False)


class DirectionEvidence(s.Serializer):
    role = s.CharField(max_length=80)
    max_ms = s.IntegerField(min_value=1)
    trace_sha256 = s.RegexField(r"^[0-9a-f]{64}$")


class BenchEvidence(s.Serializer):
    model = s.CharField(max_length=120)
    firmware = s.CharField(max_length=120)
    host_mode = s.CharField(max_length=120)
    approver = s.UUIDField()
    date = s.DateField()
    record = s.RegexField(r"^(https://|urn:)\S+$", max_length=500)
    sha256 = s.RegexField(r"^[0-9a-f]{64}$")
    directions = s.DictField(child=DirectionEvidence())

    def validate(self, evidence):
        from django.utils import timezone

        profile, directions = self.context["profile"], self.context["directions"]
        if (
            evidence["date"] > timezone.localdate()
            or evidence["approver"] != self.context["approver_id"]
        ):
            raise s.ValidationError(
                "The authenticated approver must attest to a completed sign-off."
            )
        if (
            evidence["model"] != profile["model"]
            or evidence["firmware"] != profile["firmware"]
        ):
            raise s.ValidationError(
                "The model and firmware must match the qualified profile."
            )
        if set(evidence["directions"]) != set(directions):
            raise s.ValidationError(
                "Provide signed trace evidence for every enabled direction."
            )
        for direction, entry in evidence["directions"].items():
            timing_key = {"results": "frame", "query": "query", "push": "acceptance"}[
                direction
            ]
            expected_role = (
                "serial-sender"
                if profile["transport"] == "serial-astm"
                else "tcp-server"
                if direction == "push"
                else "tcp-client"
            )
            if (
                entry["role"] != expected_role
                or expected_role not in profile["device_roles"]
                or entry["max_ms"] > profile["timing_ms"][timing_key]
            ):
                raise s.ValidationError(
                    f"The slowest reply time must be {profile['timing_ms'][timing_key]} ms "
                    f"or less, with the analyzer as {expected_role}."
                )
        return evidence


class ConnectionEdit(Input):
    connection = s.DictField()

    def validate(self, attrs):
        # Only the site-specific parts change here; bind validation checks the result.
        if not attrs["connection"] or set(attrs["connection"]) - {
            "listen",
            "peer_ip",
            "port",
            "program",
        }:
            raise s.ValidationError(
                "Change the listener, analyzer address, port or program path."
            )
        return attrs


class PauseInput(Input):
    paused = s.BooleanField()


class IgnoreInput(Input):
    codes = s.ListField(
        child=s.CharField(max_length=80), allow_empty=True, max_length=200
    )


class Reason(Input):
    reason = s.CharField(max_length=500)


class Resolution(Reason):
    disposition = s.ChoiceField(
        ["not_run", "performed", "reviewed"], default="reviewed"
    )


class OrderLocations(Input):
    locations = s.ListField(child=s.UUIDField(), max_length=200)
    encounters = s.ListField(child=s.UUIDField(), max_length=50, default=list)


class Empty(Input):
    pass
