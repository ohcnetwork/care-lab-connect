import json
import unittest
from pathlib import Path
from unittest import mock

from labconnect.protocol import (
    ProtocolError,
    get_profile,
    parse_ack,
    parse_query,
    parse_result,
    render_order,
    render_query_response,
)

ADX = "adx-heme-340-v1"
HERE = Path(__file__).resolve().parent
V = {
    k: v.encode("utf-8")
    for k, v in json.loads((HERE / "vectors" / "adx-heme-340.json").read_text()).items()
    if k != "provenance"
}
WORK = [
    dict(work_id="w1", version=1, order_code=c, specimen_type="EDTA", accession="1960")
    for c in ("WBC", "HGB")
]


def analytes(run):
    return {a["code"]: a for a in run["analytes"]}


class AdxHeme340Tests(unittest.TestCase):
    def test_manual_sample_result(self):
        run = parse_result(ADX, V["result"])
        self.assertEqual(
            (run["accession"], run["run_id"], run["sample_kind"], run["work_id"]),
            ("1960", "1960:19700103032555", "patient", None),
        )
        got = analytes(run)
        # Histogram (ED) and discriminator lines are not results.
        self.assertEqual(
            list(got),
            [
                "WBC",
                "LYM",
                "MID",
                "GRAN",
                "LYM_PER",
                "RBC",
                "HGB",
                "MCV",
                "RDW_SD",
                "PCT",
            ],
        )
        self.assertEqual(
            (got["WBC"]["value"], got["WBC"]["unit"], got["WBC"]["flags"]),
            ("10.7", "10*9/L", "H"),
        )
        self.assertEqual(got["MCV"]["unit"], "fL")
        self.assertEqual(got["RBC"]["unit"], "10*4/uL")  # left for unit review
        self.assertTrue(got["WBC"]["instrument_time"].startswith("1970-01-03T03:25:55"))

    def test_message_identity_and_optional_final_cr(self):
        run = parse_result(ADX, V["result"])
        self.assertEqual(run["message_id"], "4.20220122153539")
        # A restarted MSH-10 counter at a later time is a different message.
        later = V["result"].replace(b"20220122153539", b"20220123090000", 1)
        self.assertEqual(parse_result(ADX, later)["message_id"], "4.20220123090000")
        bare = V["result"][:-3] + b"\x1c\r"
        self.assertEqual(parse_result(ADX, bare), run)

    def test_coded_obx_maps_to_same_codes(self):
        got = analytes(parse_result(ADX, V["coded"]))
        self.assertEqual(
            list(got), ["WBC", "MID", "HGB"]
        )  # Age, mode and histogram skipped
        self.assertEqual(got["MID"]["value"], "0.6")
        # A non-numeric NM value is held as text for review, not a parse failure.
        self.assertEqual(got["HGB"]["value_type"], "text")

    def test_field_capture_matches_profile(self):
        run = parse_result(ADX, V["field"])
        # OBR-3 arrives as "1041 " and MSH-10 as 0 on this firmware.
        self.assertEqual(
            (run["accession"], run["message_id"]), ("1041", "0.20261207104336")
        )
        got = analytes(run)
        units = {a["code"]: a["unit"] for a in get_profile(ADX)["assays"]}
        # Every result maps to a profile assay with the same unit: nothing goes to review.
        self.assertEqual({c: a["unit"] for c, a in got.items()}, units)
        self.assertEqual((got["HGB"]["value"], got["HGB"]["unit"]), ("12.8", "g/dL"))
        self.assertEqual(got["PDW_CV"]["value"], "17.6")

    def test_another_adx_model_needs_only_a_profile(self):
        # A sibling model that puts the barcode in OBR-2 and calls WBC "WBC#".
        other = get_profile(ADX)
        other.update(id="adx-other-v1")
        other["driver_config"].update(sample_field="OBR-2", specimen="SERUM")
        other["assays"][0]["source_codes"] = ["WBC#"]
        wire = V["field"].replace(b"|6690-2^WBC^LN|", b"|WBC#|", 1)
        obr = next(r for r in wire.split(b"\r") if r.startswith(b"OBR|"))
        wire = wire.replace(obr, obr.replace(b"OBR|1|", b"OBR|1|BC77", 1), 1)
        with mock.patch("labconnect.protocol.messages.get_profile", return_value=other):
            run = parse_result("adx-other-v1", wire)
        self.assertEqual((run["accession"], run["specimen_type"]), ("BC77", "SERUM"))
        self.assertEqual(
            analytes(run)["WBC"]["value"],
            analytes(parse_result(ADX, V["field"]))["WBC"]["value"],
        )

    def test_qc_is_control(self):
        self.assertEqual(parse_result(ADX, V["qc"])["sample_kind"], "control")

    def test_undocumented_flag_is_not_approved(self):
        flags = {f for a in get_profile(ADX)["assays"] for f in a["flags"]}
        self.assertNotIn("RH", flags)

    def test_rejects_malformed(self):
        wire = V["result"]
        for bad in (
            wire[1:],
            wire.replace(b"|2.3.1|", b"|2.5.1|"),
            wire.replace(b"ORU^R01", b"ADT^A01"),
            wire.replace(b"OBR|4|", b"OBX|4|"),
            wire.replace(b"OBX|98|", b"OBR|98|"),
            wire.replace(b"jakc", b"j\x01kc"),
        ):
            with self.subTest(bad=bad[:40]), self.assertRaises(ProtocolError):
                parse_result(ADX, bad)

    def test_worklist_query_and_reply(self):
        q = parse_query(ADX, V["query"])
        self.assertEqual(q, dict(accession="1960", query_id="7", message_id="7"))
        ok = render_query_response(ADX, q, WORK, "ok")
        self.assertIn(b"|ORR^O02|7|P|2.3.1|", ok)
        self.assertIn(
            b"\rMSA|AA|7\rORC|AF|1960|1960\rOBR|1|1960|1960|00001^Automated Count^99MRC\r\x1c\r",
            ok,
        )
        for status in ("empty", "unknown", "unavailable"):
            reply = render_query_response(ADX, q, [], status)
            self.assertIn(b"\rMSA|AE|7\r\x1c\r", reply)
            self.assertNotIn(b"1960", reply)
        with self.assertRaises(ProtocolError):
            render_query_response(ADX, q, [{**WORK[0], "order_code": "GLU"}], "ok")

    def test_push_unsupported(self):
        with self.assertRaises(ProtocolError):
            render_order(ADX, WORK)
        with self.assertRaises(ProtocolError):
            parse_ack(ADX, V["result"])


if __name__ == "__main__":
    unittest.main()
