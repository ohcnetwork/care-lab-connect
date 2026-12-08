"""OHC synthetic chemistry reference driver: ASTM E1381/E1394 over serial, results only.

One H, one O, one or more R and an L record per session. See docs/profiles.md "Chemistry".
"""

from ..catalog import ProtocolError
from ..common import analyte, astm_payload, records, run
from . import Driver, register


def _chem_result(wire):
    rows = records(astm_payload(wire))
    if (
        len(rows) < 4
        or len(rows[0]) != 3
        or rows[0][:2] != ["H", "\\^&"]
        or len(rows[1]) not in {6, 7}
        or rows[1][:2] != ["O", "1"]
        or rows[-1] != ["L", "1", "N"]
    ):
        raise ProtocolError("invalid_chem_record_layout")
    analytes = []
    for index, row in enumerate(rows[2:-1], 1):
        if (
            len(row) != 10
            or row[:2] != ["R", str(index)]
            or not row[2].startswith("^^^")
        ):
            raise ProtocolError("invalid_chem_analyte")
        analytes.append(analyte(row[2][3:], *row[3:]))
    return run(
        rows[0][2],
        rows[1][3],
        rows[1][2],
        rows[1][4],
        rows[1][5],
        analytes,
        rows[1][6] if len(rows[1]) == 7 else "",
    )


@register
class ReferenceASTM(Driver):
    name = "lc-astm-serial"

    def parse_result(self, cfg, wire):
        return _chem_result(wire)
