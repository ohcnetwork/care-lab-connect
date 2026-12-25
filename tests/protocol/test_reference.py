import json
import unittest
from pathlib import Path

from jsonschema import ValidationError

from labconnect.protocol import (
    ProtocolError,
    get_profile,
    parse_ack,
    parse_query,
    parse_result,
    render_order,
    render_query_response,
    validate_site,
)

CBC = "cbc-hl7-v1"
CHEM = "chem-astm-v1"
HERE = Path(__file__).resolve().parent
TUBE = "LC-00031"
WORK = [
    dict(
        work_id="work-31", version=2, order_code=c, specimen_type="EDTA", accession=TUBE
    )
    for c in ("WBC", "HGB")
]


def vector(name):
    return {
        k: v.encode("ascii")
        for k, v in json.loads((HERE / "vectors" / name).read_text()).items()
        if k != "provenance"
    }


class WireTests(unittest.TestCase):
    def setUp(self):
        self.cbc = vector("cbc.json")
        self.chem = vector("chem.json")
        self.session = b"\x05" + self.chem["frame1"] + self.chem["frame2"] + b"\x04"
        self.query = parse_query(CBC, self.cbc["query"])

    def test_model_and_config_binding(self):
        profiles = [get_profile(p) for p in (CBC, CHEM)]
        self.assertEqual([p["revision"] for p in profiles], [1, 1])
        with self.assertRaises(ValidationError):
            validate_site({})
        with self.assertRaises(ProtocolError):
            get_profile("../unsafe")

    def test_portable_activity_selection(self):
        manifest = json.loads(
            (HERE.parents[1] / "profiles/sites/demo-west-activities.json").read_text()
        )
        self.assertEqual(validate_site(manifest)["activities"], manifest["activities"])
        self.assertEqual(
            validate_site({**manifest, "activities": []})["activities"], []
        )
        with self.assertRaises(ValidationError):
            validate_site({k: v for k, v in manifest.items() if k != "activities"})
        with self.assertRaises(ProtocolError):
            validate_site(
                {
                    **manifest,
                    "overrides": [
                        {"definition_id": manifest["facility_id"], "source_code": "GLU"}
                    ],
                }
            )

    def test_independent_oru(self):
        run = parse_result(CBC, self.cbc["result"])
        self.assertEqual(
            (run["run_id"], run["message_id"], run["accession"]),
            ("RUN-55", "MSG-031", TUBE),
        )
        self.assertEqual(
            (run["work_id"], run["work_version"], run["sample_kind"]),
            ("work-31", 2, "patient"),
        )
        first, second = run["analytes"]
        self.assertEqual(
            (first["value"], first["raw_value"], first["comparator"], first["flags"]),
            ("0.30", "<^0.30", "<", "LL"),
        )
        self.assertEqual(
            (first["reference_range"], second["value"]), ("4.0-11.0", "9.400")
        )
        self.assertEqual(second["instrument_time"], "2026-04-15T11:52:30+05:30")

    def test_identity_precision_and_explicit_absence(self):
        wire = (
            self.cbc["result"]
            .replace(b"|||||||P\r", b"|||||||C\r")
            .replace(b"||9.400|", b"|||")
            .replace(b"|||P|||20260415115230\r", b"|||C|||\r")
        )
        run = parse_result(CBC, wire)
        self.assertEqual(run["sample_kind"], "calibrator")
        self.assertEqual(run["analytes"][1]["value_type"], "missing")
        self.assertEqual(run["analytes"][1]["instrument_time"], "")
        self.assertEqual(run["analytes"][1]["status"], "C")
        self.assertEqual(
            parse_result(CBC, wire.replace(b"|||||||C\r", b"|||||||Q\r"))[
                "sample_kind"
            ],
            "control",
        )
        qualitative = wire.replace(b"|NM|HGB|||", b"|CWE|HGB||DETECTED^Detected|")
        self.assertEqual(
            parse_result(CBC, qualitative)["analytes"][1]["value"], "DETECTED^Detected"
        )

    def test_malformed_source_is_held(self):
        for original, replacement in [
            (b"OBX|2", b"OBX|1"),
            (b"HGB", b"WBC"),
            (b"9.400", b"NaN"),
            (b"+0530", b"+3300"),
            (b"|AL|NE", b"|NE|NE"),
            (b"^2|RUN", b"^0|RUN"),
            (b"|||||||P\r", b"|||||||X\r"),
            (b"OBR|1", b"PID|1"),
        ]:
            with self.subTest(original=original), self.assertRaises(ProtocolError):
                parse_result(CBC, self.cbc["result"].replace(original, replacement))

    def test_query_and_order(self):
        self.assertEqual(
            self.query, dict(message_id="CTX-02", query_id="TAG-04", accession=TUBE)
        )
        response = render_query_response(CBC, self.query, WORK, "ok")
        self.assertIn(
            b"MSA|AA|CTX-02\rQAK|TAG-04|OK\rZWO|work-31|2|WBC|EDTA\r", response
        )
        for status in ["empty", "unknown"]:
            msg = render_query_response(CBC, self.query, [], status)
            self.assertIn(b"QAK|TAG-04|NF\r", msg)
            self.assertNotIn(TUBE.encode(), msg)
        outage = render_query_response(CBC, self.query, [], "unavailable")
        self.assertIn(b"QAK|TAG-04|AE\rERR|||207^UNAVAILABLE\r", outage)
        push = render_order(CBC, WORK)
        self.assertIn(b"OML^O21|work-31.2|", push)
        self.assertTrue(push.endswith(self.cbc["push_body"] + b"\x1c\r"))
        self.assertEqual(
            parse_ack(CBC, self.cbc["ack"]), dict(message_id="work-31.2", code="AA")
        )
        with self.assertRaises(ProtocolError):
            parse_ack(CBC, self.cbc["ack"].replace(b"MSA|AA", b"MSA|CA"))

    def test_no_unqualified_dispatch(self):
        for field, bad in [
            ("order_code", "GLU"),
            ("specimen_type", "SERUM"),
            ("accession", "OTHER"),
            ("work_id", "OTHER"),
            ("version", True),
        ]:
            with self.subTest(field=field), self.assertRaises(ProtocolError):
                render_order(CBC, [WORK[0], {**WORK[1], field: bad}])
        with self.assertRaises(ProtocolError):
            render_order(CBC, [WORK[0], WORK[0]])
        with self.assertRaises(ProtocolError):
            render_query_response(CBC, self.query, WORK, "empty")
        with self.assertRaises(ProtocolError):
            render_order(CHEM, WORK)
        with self.assertRaises(ProtocolError):
            parse_query(CHEM, self.cbc["query"])

    def test_query_does_not_mix_amendments(self):
        with self.assertRaises(ProtocolError):
            render_query_response(
                CBC, self.query, [WORK[0], {**WORK[1], "version": 3}], "ok"
            )
        rsp = render_query_response(
            CBC, self.query, [WORK[0], {**WORK[1], "work_id": "work-32"}], "ok"
        )
        self.assertIn(b"ZWO|work-32|2|HGB|EDTA", rsp)

    def test_reject_unrecognized_profile_and_abandoned_messages(self):
        for wire in [
            b"",
            self.cbc["query"][:-1],
            self.cbc["query"] * 2,
            self.cbc["query"].replace(b"LC-00031", b"LC-00031~OTHER"),
            self.cbc["query"].replace(b"2.5.1", b"2.3.1"),
        ]:
            with self.subTest(size=len(wire)), self.assertRaises(ProtocolError):
                parse_query(CBC, wire)
        for wire in [
            self.cbc["result"].replace(b"9.400", b"9.4~10"),
            self.cbc["result"].replace(b"<^0.30", b"<0.30"),
            self.cbc["result"].replace(b"MSG-031", b"X" * 1048576),
        ]:
            with self.subTest(size=len(wire)), self.assertRaises(ProtocolError):
                parse_result(CBC, wire)

    def test_independent_chem(self):
        run = parse_result(CHEM, self.session)
        self.assertEqual(
            (run["message_id"], run["run_id"], run["accession"]),
            ("CH-031", "RUN-55", TUBE),
        )
        self.assertEqual(run["analytes"][0]["value"], "104.00")
        self.assertEqual(run["analytes"][0]["unit"], "mg/dL")
        self.assertEqual(
            parse_result(
                CHEM,
                b"\x05" + self.chem["frame1"] * 2 + self.chem["frame2"] * 2 + b"\x04",
            ),
            run,
        )

    def test_incomplete_corrupt_and_reordered_chem(self):
        for wire in [
            self.session[1:],
            self.session[:-1],
            self.session.replace(b"\x17D2", b"\x1702"),
            self.session.replace(b"\x022", b"\x023"),
            b"\x05" + self.chem["frame1"] + b"\x04",
            b"\x05" + self.chem["frame2"] + self.chem["frame1"] + b"\x04",
        ]:
            with self.subTest(length=len(wire)), self.assertRaises(ProtocolError):
                parse_result(CHEM, wire)


if __name__ == "__main__":
    unittest.main()
