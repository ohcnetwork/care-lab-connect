"""OHC synthetic CBC reference driver: HL7 v2.5.1 over MLLP.

Results ORU^R01 (SPM/OBR/OBX), worklist QBP^Q11 -> RSP^K11 with ZWO rows, and order push
OML^O21 -> ORL^O22. See docs/profiles.md "CBC" for the wire contract.
"""

from datetime import UTC, datetime

from ..catalog import ProtocolError
from ..common import MAX_WIRE, analyte, identifier, mllp, run, work_items
from . import Driver, register


def _header(row, kind, commit, application):
    if (
        len(row) != 16
        or row[:2] != ["MSH", "^~\\&"]
        or row[8] != kind
        or row[10:12] != ["P", "2.5.1"]
        or row[14:16] != [commit, application]
    ):
        raise ProtocolError("unsupported_header")
    return identifier(row[9])


def _hl7_result(wire):
    rows = mllp(wire)
    if (
        len(rows) < 4
        or rows[1][0] != "SPM"
        or len(rows[1]) != 12
        or rows[2][0] != "OBR"
        or len(rows[2]) != 4
    ):
        raise ProtocolError("invalid_oru_layout")
    msg = _header(rows[0], "ORU^R01", "AL", "NE")
    analytes = []
    for index, r in enumerate(rows[3:], 1):
        if len(r) != 15 or r[:2] != ["OBX", str(index)]:
            raise ProtocolError("invalid_obx")
        analytes.append(analyte(r[3], r[5], r[6], r[7], r[8], r[11], r[14], r[2]))
    return run(
        msg, rows[2][3], rows[1][2], rows[1][4], rows[1][11], analytes, rows[2][2]
    )


def _parse_query(wire):
    rows = mllp(wire)
    if len(rows) != 2 or len(rows[1]) != 4 or rows[1][:2] != ["QPD", "LC-WORK"]:
        raise ProtocolError("invalid_query_layout")
    message_id = _header(rows[0], "QBP^Q11", "NE", "AL")
    return dict(
        accession=identifier(rows[1][3]),
        query_id=identifier(rows[1][2]),
        message_id=message_id,
    )


def _output(kind, control, segments, commit="NE", app="NE"):
    time = datetime.now(UTC).strftime("%Y%m%d%H%M%S+0000")
    header = [
        "MSH",
        "^~\\&",
        "CARE",
        "LAB",
        "CBC",
        "LAB",
        time,
        "",
        kind,
        control,
        "P",
        "2.5.1",
        "",
        "",
        commit,
        app,
    ]
    body = "\r".join("|".join(seg) for seg in [header, *segments]) + "\r"
    out = b"\x0b" + body.encode("ascii") + b"\x1c\r"
    if len(out) > MAX_WIRE:
        raise ProtocolError("too_many_work_items")
    return out


def _work_rows(cfg, work, accession):
    return [["ZWO", *item] for item in work_items(cfg, work, accession)]


def _render_query_response(cfg, query, work, status):
    msg, qid = identifier(query["message_id"]), identifier(query["query_id"])
    unavailable = status == "unavailable"
    qak = {"ok": "OK", "empty": "NF", "unknown": "NF", "unavailable": "AE"}[status]
    rows = [["MSA", "AE" if unavailable else "AA", msg], ["QAK", qid, qak]]
    if unavailable:
        rows.append(["ERR", "", "", "207^UNAVAILABLE"])
    rows.extend(_work_rows(cfg, work, identifier(query["accession"])))
    return _output("RSP^K11", msg, rows)


def _render_order(cfg, work):
    accession = identifier(work[0]["accession"])
    rows = _work_rows(cfg, work, accession)
    if len({(r[1], r[2], r[4]) for r in rows}) != 1:
        raise ProtocolError("push_requires_one_assignment")
    control = f"{rows[0][1]}.{rows[0][2]}"
    return _output(
        "OML^O21", control, [["SPM", "1", accession, "", rows[0][4]], *rows], app="AL"
    )


def _parse_ack(wire):
    rows = mllp(wire)
    if (
        len(rows) != 2
        or len(rows[1]) != 3
        or rows[1][0] != "MSA"
        or rows[1][1] not in {"AA", "AE", "AR"}
    ):
        raise ProtocolError("invalid_application_ack")
    _header(rows[0], "ORL^O22", "NE", "NE")
    return dict(message_id=identifier(rows[1][2]), code=rows[1][1])


@register
class ReferenceHL7(Driver):
    name = "lc-hl7-2.5.1"

    def parse_result(self, cfg, wire):
        return _hl7_result(wire)

    def parse_query(self, cfg, wire):
        return _parse_query(wire)

    def render_query_response(self, cfg, query, work, status):
        return _render_query_response(cfg, query, work, status)

    def render_order(self, cfg, work):
        return _render_order(cfg, work)

    def parse_ack(self, cfg, wire):
        return _parse_ack(wire)
