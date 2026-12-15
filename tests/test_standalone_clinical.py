"""Stock HTTP and crash-recovery invariants independent of a live CARE installation."""

import json
import os
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock, patch
from uuid import uuid4

import requests
from django.test import SimpleTestCase, override_settings

from standalone.care_api import Care, CareUnavailable, Credentials
from standalone.clinical_results import NeedsReview, _apply, _matching_report

FACILITY = "11ef06f5-90ec-47b9-ac8d-cfde55eec817"


def response(status, data):
    result = requests.Response()
    result.status_code = status
    result._content = json.dumps(data).encode()
    return result


@override_settings(LABCONNECT_FACILITY_ID=FACILITY)
class ClinicalTransportTests(SimpleTestCase):
    def setUp(self):
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "CARE_API_URL": "https://care.example.test",
                    "CARE_SERVICE_USERNAME": "bridge",
                    "CARE_SERVICE_PASSWORD": "synthetic-test",
                },
                clear=True,
            )
        )
        # No database here: these tests use the env-file connection.
        self.enterContext(patch("standalone.site.saved", return_value=None))

    def test_native_jwt_refresh_shared_across_threads_without_relogin(self):
        cached = Credentials()
        a, b = Care(cached), Care(cached)
        with (
            patch.object(
                a.session,
                "request",
                side_effect=[
                    response(200, {"access": "A", "refresh": "R"}),
                    response(200, {}),
                ],
            ) as first,
            patch.object(
                b.session,
                "request",
                side_effect=[
                    response(401, {}),
                    response(200, {"access": "B", "refresh": "R2"}),
                    response(200, {}),
                ],
            ) as second,
        ):
            a.request("GET", a.core + "object/")
            b.request("GET", b.core + "object/")
        self.assertEqual(first.call_count, 2)
        self.assertTrue(first.call_args_list[0].args[1].endswith("/auth/login/"))
        self.assertEqual(
            second.call_args_list[0].kwargs["headers"], {"Authorization": "Bearer A"}
        )
        self.assertTrue(
            second.call_args_list[1].args[1].endswith("/auth/token/refresh/")
        )
        self.assertEqual(second.call_args_list[1].kwargs["json"], {"refresh": "R"})
        self.assertEqual(
            second.call_args_list[2].kwargs["headers"], {"Authorization": "Bearer B"}
        )
        self.assertEqual(a._authenticate(rejected="A"), "B")

    def test_binds_only_configured_facility_and_never_follows_redirect(self):
        care = Care()
        self.assertEqual(care.facility, FACILITY)
        with (
            patch.dict(os.environ, {"CARE_FACILITY_ID": str(uuid4())}),
            self.assertRaises(CareUnavailable),
        ):
            Care()
        with (
            patch.object(
                care.session, "request", return_value=response(302, {})
            ) as remote,
            self.assertRaises(CareUnavailable),
        ):
            care.request("GET", care.core + "object/")
        self.assertFalse(remote.call_args.kwargs["allow_redirects"])
        self.assertEqual(remote.call_count, 1)

    def test_wrong_facility_wrong_specimen_duplicate_or_denied_are_not_free_aliases(
        self,
    ):
        care = Care()
        care.credentials.access = "A"
        accession, order_id, tube_id = "SYNTH-001", str(uuid4()), str(uuid4())
        order = {"id": order_id, "encounter": {"facility": {"id": FACILITY}}}
        scan = {
            "id": tube_id,
            "accession_identifier": accession,
            "service_request": order,
        }
        for remote in [
            [response(403, {})],
            [
                response(
                    400,
                    {
                        "detail": "Multiple specimens found with the same accession identifier"
                    },
                )
            ],
            [
                response(
                    200,
                    {
                        **scan,
                        "service_request": {
                            **order,
                            "encounter": {"facility": {"id": str(uuid4())}},
                        },
                    },
                )
            ],
            [
                response(200, scan),
                response(200, {**order, "specimens": [{**scan, "id": str(uuid4())}]}),
            ],
        ]:
            with (
                self.subTest(remote=remote),
                patch.object(care.session, "request", side_effect=remote),
            ):
                self.assertEqual(care.label(accession), ("blocked", None))
        with patch.object(care.session, "request", return_value=response(404, {})):
            self.assertEqual(care.label(accession), ("absent", None))
        with patch.object(
            care.session,
            "request",
            side_effect=[
                response(200, scan),
                response(200, {**order, "specimens": [scan]}),
            ],
        ) as remote:
            self.assertEqual(care.tube(accession)[1]["id"], tube_id)
            self.assertIn(
                f"/facility/{FACILITY}/service_request/{order_id}/",
                remote.call_args.args[1],
            )
        with (
            patch.object(care.session, "request", side_effect=requests.ReadTimeout),
            self.assertRaises(CareUnavailable),
        ):
            care.tube(accession)

    def test_unanswered_clinical_post_is_issued_once(self):
        care = Care()
        care.credentials.access = "A"
        with (
            patch.object(
                care.session, "request", side_effect=requests.ReadTimeout
            ) as remote,
            self.assertRaises(CareUnavailable),
        ):
            care.add_observation(uuid4(), uuid4(), {})
        self.assertEqual(remote.call_count, 1)


class DurableReadbackTests(SimpleTestCase):
    def setUp(self):
        self.sr, self.patient, self.encounter, self.definition, self.obs = [
            str(uuid4()) for _ in range(5)
        ]
        self.order = {
            "id": self.sr,
            "encounter": {
                "id": self.encounter,
                "patient": {"id": self.patient},
                "facility": {"id": FACILITY},
            },
        }
        self.value = {
            "value": "1.20",
            "unit": {"code": "mg/dL", "system": "http://unitsofmeasure.org"},
        }
        self.expected = {
            "note": "Unique synthetic source",
            "definition_id": self.definition,
            "value": self.value,
            "effective_datetime": "2026-12-06T12:30:00+05:30",
            "value_type": "quantity",
        }
        self.observation = {
            "id": self.obs,
            "note": self.expected["note"],
            "created_by": {"username": "bridge"},
            "updated_by": {"username": "bridge"},
            "status": "final",
            "value_type": "quantity",
            "effective_datetime": "2026-12-06T07:00:00Z",
            "value": self.value,
            "observation_definition": {"id": self.definition},
        }
        self.report = {
            "id": str(uuid4()),
            "encounter": self.order["encounter"],
            "service_request": {"id": self.sr},
            "created_by": {"username": "bridge"},
            "status": "preliminary",
            "observations": [self.observation],
        }
        self.care = Mock(username="bridge", facility=FACILITY)
        self.care.report.return_value = self.report

    def recover(self):
        row = SimpleNamespace(
            attempted_at=True,
            patient_id=self.patient,
            report_id=self.report["id"],
            expected=self.expected,
            assignment=SimpleNamespace(service_request_id=self.sr),
            run=SimpleNamespace(
                device=SimpleNamespace(gateway=SimpleNamespace(facility_id=FACILITY))
            ),
        )
        with patch("standalone.clinical_results.scoped", return_value=self.care):
            _apply(row, {})
        self.care.add_observation.assert_not_called()
        self.care.create_report.assert_not_called()
        return row

    def test_recovery_of_unanswered_post_requires_exact_readback(self):
        self.assertEqual(self.recover().observation_id, self.obs)
        changes: list[dict[str, Any]] = [
            {"created_by": {"username": "other"}},
            {"updated_by": {"username": "other"}},
            {"status": "amended"},
            {"value_type": "text"},
            {"effective_datetime": "2026-12-07T07:00:00Z"},
            {"value": {**self.value, "value": "1.21"}},
            {"observation_definition": {"id": str(uuid4())}},
        ]
        for change in changes:
            with self.subTest(change=change), self.assertRaises(NeedsReview):
                self.report["observations"] = [{**self.observation, **change}]
                self.recover()
        for observations in [[], [self.observation, self.observation]]:
            self.report["observations"] = observations
            with self.assertRaises(NeedsReview):
                self.recover()
        self.care.add_observation.assert_not_called()

    def test_loss_of_report_ack_and_final_or_duplicate_report(self):
        anchor = Mock(patient_id=self.patient, report_id=None, attempted_at=True)
        marker = "Unique synthetic report"
        self.report["note"] = marker
        self.care.reports.return_value = [self.report]
        found = _matching_report(self.care, self.order, anchor, marker)
        self.assertEqual(found["id"], self.report["id"])
        anchor.save.assert_called_once_with(update_fields=["report_id"])
        anchor.report_id = None
        for listing in [
            [],
            [self.report, self.report],
            [{**self.report, "status": "final"}],
            [{**self.report, "note": "someone else"}],
        ]:
            with self.subTest(listing=listing), self.assertRaises(NeedsReview):
                self.care.reports.return_value = listing
                _matching_report(self.care, self.order, anchor, marker)
        self.care.create_report.assert_not_called()
