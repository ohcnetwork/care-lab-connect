"""Shared by every driver: identifiers, framing helpers and the normalized run/analyte shapes."""

import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from .catalog import ProtocolError

MAX_WIRE = 1024 * 1024
ID = re.compile(r"[a-zA-Z0-9_.:/-]{1,96}\Z")
NUMBER = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)\Z")
ROLES = {"P": "patient", "Q": "control", "C": "calibrator"}


def identifier(value):
    if not isinstance(value, str) or not ID.fullmatch(value):
        raise ProtocolError("invalid_identifier")
    return value


def records(data):
    if not data.endswith(b"\r") or not re.fullmatch(rb"[ -~\r]+", data):
        raise ProtocolError("invalid_record_encoding")
    return [line.split("|") for line in data[:-1].decode("ascii").split("\r")]


def mllp(wire):
    if (
        not isinstance(wire, bytes)
        or len(wire) > MAX_WIRE
        or not wire.startswith(b"\x0b")
        or not wire.endswith(b"\x1c\r")
    ):
        raise ProtocolError("invalid_mllp")
    return records(wire[1:-2])


def timestamp(value):
    if value == "":
        return ""
    if not re.fullmatch(r"[0-9]{14}(?:[+-][0-9]{4})?", value):
        raise ProtocolError("invalid_instrument_time")
    try:
        if len(value) == 14:
            dt = datetime.strptime(value, "%Y%m%d%H%M%S").replace(
                tzinfo=timezone(timedelta(hours=5, minutes=30))
            )
        else:
            dt = datetime.strptime(value, "%Y%m%d%H%M%S%z")
    except ValueError as exc:
        raise ProtocolError("invalid_instrument_time") from exc
    return dt.isoformat()


def analyte(code, raw, unit, interval, flags, status, time, kind):
    if status not in {"P", "F", "C"} or kind not in {"NM", "SN", "ST", "CWE"}:
        raise ProtocolError("unsupported_value_or_status")
    if "\\" in "".join((raw, unit, interval, flags)) or "~" in raw:
        raise ProtocolError("unsupported_escape_or_repetition")
    if len(raw) > 512:
        raise ProtocolError("value_too_long")
    comp = ""
    value = raw
    typ = {"NM": "numeric", "SN": "numeric", "ST": "text", "CWE": "coded"}[kind]
    if raw == "":
        typ = "missing"
    elif typ == "numeric":
        if kind == "SN":
            parts = raw.split("^")
            if len(parts) != 2 or parts[0] not in {"<", ">", "<=", ">="}:
                raise ProtocolError("invalid_comparator")
            comp, value = parts
        if not NUMBER.fullmatch(value) or not Decimal(value).is_finite():
            raise ProtocolError("invalid_decimal")
    return dict(
        code=identifier(code),
        value=value,
        raw_value=raw,
        comparator=comp,
        unit=unit,
        reference_range=interval,
        flags=flags,
        status=status,
        instrument_time=timestamp(time),
        raw_instrument_time=time,
        value_type=typ,
    )


def run(message_id, run_id, accession, specimen_type, role, analytes, echo):
    if (
        role not in ROLES
        or not analytes
        or len({a["code"] for a in analytes}) != len(analytes)
    ):
        raise ProtocolError("invalid_run")
    work_id = work_version = None
    if echo:
        pieces = echo.split("^")
        if len(pieces) != 2 or not re.fullmatch(r"[1-9][0-9]{0,8}", pieces[1]):
            raise ProtocolError("invalid_work_reference")
        work_id, work_version = identifier(pieces[0]), int(pieces[1])
    return dict(
        work_id=work_id,
        work_version=work_version,
        message_id=identifier(message_id),
        run_id=identifier(run_id),
        accession=identifier(accession),
        specimen_type=identifier(specimen_type),
        sample_kind=ROLES[role],
        analytes=analytes,
    )


def astm_payload(wire):
    if (
        not isinstance(wire, bytes)
        or len(wire) > MAX_WIRE
        or not wire.startswith(b"\x05")
        or not wire.endswith(b"\x04")
    ):
        raise ProtocolError("incomplete_astm_session")
    pos, expected = 1, 1
    chunks = []
    previous = b""
    complete = False
    while pos < len(wire) - 1:
        m = ASTM_FRAME.match(wire, pos)
        if not m:
            raise ProtocolError("invalid_astm_frame")
        pos = m.end()
        seq, chunk, term, check = m.groups()
        if sum(seq + chunk + term) % 256 != int(check, 16):
            raise ProtocolError("invalid_astm_checksum")
        if previous == m[0]:
            continue
        if complete or int(seq) != expected:
            raise ProtocolError("astm_frame_sequence")
        previous = m[0]
        expected = (expected + 1) % 8
        chunks.append(chunk)
        complete = term == b"\x03"
    if not complete:
        raise ProtocolError("incomplete_astm_session")
    return b"".join(chunks)


ASTM_FRAME = re.compile(rb"\x02([0-7])([ -~\r]{1,240})([\x17\x03])([A-F0-9]{2})\r\n")


def work_items(profile, work, accession):
    """Validated (work_id, revision, order code, specimen) for one tube's assignments."""
    qualified = {(a["code"], a["specimen"]) for a in profile["assays"]}
    seen = set()
    revisions: dict[str, str] = {}
    items = []
    for w in work:
        version = w["version"]
        if type(version) is not int or version <= 0 or w["accession"] != accession:
            raise ProtocolError("invalid_assignment_version_or_scope")
        key = (
            identifier(str(w["work_id"])),
            str(version),
            identifier(w["order_code"]),
            identifier(w["specimen_type"]),
        )
        if key in seen or key[2:] not in qualified:
            raise ProtocolError("duplicate_or_unqualified_order")
        if revisions.setdefault(key[0], key[1]) != key[1]:
            raise ProtocolError("mixed_work_revisions")
        seen.add(key)
        items.append(key)
    return items
