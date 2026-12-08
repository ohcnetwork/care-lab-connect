"""ADX HL7 v2.3.1 family over MLLP (ADX-HEME-340 first), per the vendor HL7 interface manuals.

Shared by the family: MLLP framing, MSH checks, OBX parsing and the ORM^O01/ORR^O02
worklist. A new model in the family is a profile only.
"""

import re
from datetime import datetime, timedelta, timezone

from ..catalog import ProtocolError
from ..common import MAX_WIRE, NUMBER, analyte, identifier, run, work_items
from . import Driver, register

CONFIG_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "description": "ADX HL7 v2.3.1 family: where this model puts the sample ID, which OBX are not results, and how it asks for work.",
    "properties": {
        "sample_field": {"enum": ["OBR-2", "OBR-3"]},
        "specimen": {"type": "string", "minLength": 1},
        "not_results": {"type": "string", "minLength": 1, "format": "regex"},
        "worklist": {"enum": ["none", "orm-o01"]},
        "order_item": {"type": "string", "minLength": 1},
    },
    "required": ["sample_field", "specimen", "not_results", "worklist"],
    "allOf": [
        {
            "if": {"properties": {"worklist": {"const": "orm-o01"}}},
            "then": {"required": ["order_item"]},
        }
    ],
}


# Per model, in the profile's "driver_config" block
# and each assay's source_codes: where the sample ID is, which OBX are not results, and
# the names or codes each assay arrives under (plain "Lymph#" or coded "731-0^LYM#^LN").
def _adx_model(cfg):
    codes = {
        alias.upper().replace(" ", ""): a["code"]
        for a in cfg["assays"]
        for alias in a["source_codes"]
    }
    return cfg["driver_config"], codes, re.compile(cfg["driver_config"]["not_results"])


def _adx_records(wire):
    if (
        not isinstance(wire, bytes)
        or len(wire) > MAX_WIRE
        or not wire.startswith(b"\x0b")
        or not wire.endswith(b"\x1c\r")
    ):
        raise ProtocolError("invalid_mllp")
    try:
        # MSH-18 UNICODE means UTF-8; the last segment's CR before FS is optional in practice.
        text = wire[1:-2].decode("utf-8").removesuffix("\r")
    except UnicodeDecodeError as exc:
        raise ProtocolError("invalid_record_encoding") from exc
    if re.search(r"[\x00-\x0c\x0e-\x1f\x7f]", text):
        raise ProtocolError("invalid_record_encoding")
    return [line.split("|") for line in text.split("\r")]


def _adx_header(row, kind):
    if (
        len(row) < 12
        or row[:2] != ["MSH", "^~\\&"]
        or row[8] != kind
        or row[10] not in {"P", "Q"}
        or row[11] != "2.3.1"
    ):
        raise ProtocolError("unsupported_header")
    return identifier(row[9]), row[10]


def _field(row, index):
    return row[index].split("^")[0].strip() if len(row) > index else ""


def _adxanalyte(row, time, codes):
    row = row + [""] * (15 - len(row))
    key = _field(row, 3).upper().replace(" ", "")
    # shortcut: unknown names are made identifier-safe for review; add them to the profile's source_codes once seen on a bench.
    code = (
        codes.get(key)
        or re.sub(
            r"[^A-Za-z0-9_.:/-]", "_", key.replace("#", "_N").replace("%", "_PER")
        )[:96]
    )
    raw = row[5]
    kind = "NM" if raw == "" or NUMBER.fullmatch(raw) else "ST"
    # Unit spelling only, no value change: UCUM writes 10*9/L, and 1 um^3 is exactly 1 fL.
    unit = re.sub(r"^10\^([0-9]+)/", r"10*\1/", row[6].strip())
    unit = "fL" if unit in {"um^3", "um3"} else unit
    obx_time = row[14] or time
    return analyte(code, raw, unit, row[7], row[8], row[11], obx_time, kind)


def _adx_result(cfg, wire):
    hl7, codes, not_result = _adx_model(cfg)
    rows = _adx_records(wire)
    msg, role = _adx_header(rows[0], "ORU^R01")
    at = [i for i, r in enumerate(rows) if r[0] == "OBR"]
    if len(at) != 1:
        raise ProtocolError("invalid_oru_layout")
    obr = rows[at[0]] + [""] * 8
    accession = _field(obr, int(hl7["sample_field"].removeprefix("OBR-")))
    # Short TS forms are legal HL7 but not an exact instant; keep them out of instrument_time.
    tested = obr[7] if re.fullmatch(r"[0-9]{14}", obr[7]) else ""
    analytes = [
        _adxanalyte(r, tested, codes)
        for r in rows[at[0] + 1 :]
        if r[0] == "OBX"
        and len(r) > 3
        and r[2] == "NM"
        and not not_result.search(r[3].upper().replace(" ", ""))
    ]
    run_id = f"{accession}:{tested}" if tested else accession
    # MSH-10 is a small counter that can restart; MSH-7 keeps distinct messages distinct.
    sent = re.sub(r"[^0-9]", "", rows[0][6])
    message_id = f"{msg}.{sent}" if sent else msg
    return run(message_id, run_id, accession, hl7["specimen"], role, analytes, "")


def _adx_query(wire):
    rows = _adx_records(wire)
    msg, role = _adx_header(rows[0], "ORM^O01")
    orc = [r for r in rows if r[0] == "ORC"]
    if role != "P" or len(orc) != 1:
        raise ProtocolError("invalid_query_layout")
    accession = _field(orc[0], 3) or _field(orc[0], 2)
    return dict(accession=identifier(accession), query_id=msg, message_id=msg)


def _adx_query_response(cfg, query, work, status):
    msg = identifier(query["message_id"])
    accession = identifier(query["accession"])
    work_items(cfg, work, accession)  # validates scope and assay qualification
    # One panel per tube: ORR carries the tube and the model's order item, not per-assay rows.
    rows = [f"MSA|AA|{msg}"] if status == "ok" else [f"MSA|AE|{msg}"]
    if status == "ok":
        rows += [
            f"ORC|AF|{accession}|{accession}",
            f"OBR|1|{accession}|{accession}|{cfg['driver_config']['order_item']}",
        ]
    time = datetime.now(timezone(timedelta(hours=5, minutes=30))).strftime(
        "%Y%m%d%H%M%S"
    )
    header = f"MSH|^~\\&|LIS||||{time}||ORR^O02|{msg}|P|2.3.1||||||UNICODE"
    out = b"\x0b" + "\r".join([header, *rows]).encode("utf-8") + b"\r\x1c\r"
    if len(out) > MAX_WIRE:
        raise ProtocolError("too_many_work_items")
    return out


@register
class ADXHL7(Driver):
    name = "adx-hl7-2.3.1"
    config_schema = CONFIG_SCHEMA

    def check_profile(self, cfg):
        super().check_profile(cfg)
        if any(not a.get("source_codes") for a in cfg["assays"]):
            raise ProtocolError("adx_assay_without_source_codes")

    def parse_result(self, cfg, wire):
        return _adx_result(cfg, wire)

    def parse_query(self, cfg, wire):
        if cfg["driver_config"]["worklist"] != "orm-o01":
            raise ProtocolError("query_unsupported")
        return _adx_query(wire)

    def render_query_response(self, cfg, query, work, status):
        return _adx_query_response(cfg, query, work, status)
