"""Stock HTTP and crash-recovery invariants independent of a live CARE installation."""

import json
import os
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock, patch
from uuid import UUID, uuid4

import requests
from django.test import SimpleTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APITransactionTestCase

from standalone.care_api import Care, CareUnavailable, Credentials
from standalone.clinical_models import SourceAnalyte
from standalone.clinical_results import (
    NeedsReview,
    _apply,
    _matching_report,
    process_receipt,
)
from standalone.models import Assignment, Device, Receipt
from tests.test_standalone_activity import FACILITY as ACTIVITY_FACILITY
from tests.test_standalone_activity import SetupActivities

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

    def test_idle_pooled_sockets_are_dropped_before_reuse(self):
        care = Care()
        care.credentials.access = "A"
        with (
            patch.object(care.session, "close") as close,
            patch.object(care.session, "request", return_value=response(200, {})),
        ):
            care.request("GET", care.core + "object/")
            care.request("GET", care.core + "object/")
            self.assertEqual(
                close.call_count, 1
            )  # only the first call followed idle time
            care.last_used -= 31
            care.request("GET", care.core + "object/")
            self.assertEqual(close.call_count, 2)

    def test_login_hiccup_is_retried_on_the_next_click(self):
        care = Care()
        with patch.object(
            care.session,
            "request",
            side_effect=[
                response(503, {}),
                response(200, {"access": "A", "refresh": "R"}),
                response(200, {}),
            ],
        ):
            with self.assertRaises(CareUnavailable) as failed:
                care.request("GET", care.core + "object/")
            self.assertIn("HTTP 503", str(failed.exception.detail))
            care.request("GET", care.core + "object/")

    def test_rejected_password_waits_and_says_so(self):
        care = Care()
        with patch.object(
            care.session, "request", return_value=response(401, {})
        ) as remote:
            for _ in range(2):
                with self.assertRaises(CareUnavailable) as failed:
                    care.request("GET", care.core + "object/")
        self.assertEqual(remote.call_count, 1)
        self.assertIn("username or password", str(failed.exception.detail))
        self.assertIn("Next try in", str(failed.exception.detail))

    def test_failures_are_logged_with_reason_and_masked_ids(self):
        care = Care()
        care.credentials.access = "A"
        order = str(uuid4())
        path = care.core + "service_request/" + order + "/"
        with (
            patch.object(care.session, "request", return_value=response(403, {})),
            self.assertLogs("standalone.care_api", "WARNING") as logs,
            self.assertRaises(CareUnavailable) as failed,
        ):
            care.request("GET", path)
        self.assertIn("HTTP 403", str(failed.exception.detail))
        self.assertIn(
            "GET facility/{id}/service_request/{id}/: HTTP 403", logs.output[0]
        )
        self.assertNotIn(order, logs.output[0])
        with (
            patch.object(care.session, "request", side_effect=requests.ReadTimeout()),
            self.assertLogs("standalone.care_api", "WARNING") as logs,
            self.assertRaises(CareUnavailable) as failed,
        ):
            care.request("GET", path)
        self.assertIn("timed out", logs.output[0])
        self.assertIn("4 seconds", str(failed.exception.detail))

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
        self.expected: dict[str, Any] = {
            "note": "Unique synthetic source",
            "definition_id": self.definition,
            "value": self.value,
            "effective_datetime": "2026-12-06T12:30:00+05:30",
            "value_type": "quantity",
        }
        self.observation: dict[str, Any] = {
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

    def test_component_readback_requires_every_component(self):
        part: dict[str, Any] = {
            "code": {"system": "http://loinc.org", "code": "736-9"},
            "value": {"value": "20.0", "unit": self.value["unit"]},
            "note": "Lab Connect source 1.",
        }
        other: dict[str, Any] = {
            **part,
            "code": {"system": "http://loinc.org", "code": "731-0"},
        }
        self.expected.update(value={}, components=[part, other])
        self.observation.update(value={}, component=[other, part])
        self.assertEqual(self.recover().observation_id, self.obs)
        for components in [
            [part],
            [part, other, other],
            [part, {**other, "note": "changed"}],
            [part, {**other, "value": {**other["value"], "value": "21.0"}}],
            [part, {**other, "code": {"system": "urn:other", "code": "731-0"}}],
        ]:
            with self.subTest(components=components), self.assertRaises(NeedsReview):
                self.report["observations"] = [
                    {**self.observation, "component": components}
                ]
                self.recover()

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


@override_settings(
    LABCONNECT_TENANT="configuration",
    LABCONNECT_FACILITY_ID=ACTIVITY_FACILITY,
    LABCONNECT_DEMO=True,
)
class ComponentRoundTrip(SetupActivities, APITransactionTestCase):
    """One CARE observation with components from six ADX differential values."""

    def setUp(self):
        super().setUp()
        self.results_only_adx()
        self.diff = self.differential()
        self.panel["observation_result_requirements"].append(self.diff)
        chosen = self.selection(
            self.panel,
            overrides=[
                {
                    "definition_id": self.diff["id"],
                    "component_code": c,
                    "source_code": a,
                }
                for c, _, a, _ in self.PARTS
            ],
        )
        self.assertEqual(self.confirm(chosen).status_code, 200)
        Device.objects.filter(pk=self.device.pk).update(status="bench_verified")
        self.device.refresh_from_db()
        self.location, self.patient = str(uuid4()), str(uuid4())
        self.tube = {
            "id": str(uuid4()),
            "accession_identifier": "1960",
            "status": "available",
            "received_time": "2026-12-08T09:00:00+05:30",
            "specimen_type": {"system": "urn:test:specimens", "code": "LP15247-7"},
            "specimen_definition": {"id": self.specimen["id"]},
        }
        self.order = {
            "id": str(uuid4()),
            "status": "active",
            "intent": "order",
            "activity_definition": {"id": self.panel["id"]},
            "created_date": "2026-12-08T08:00:00+05:30",
            "modified_date": "2026-12-08T08:00:00+05:30",
            "locations": [{"id": self.location}],
            "specimens": [self.tube],
            "diagnostic_reports": [],
            "encounter": {
                "id": str(uuid4()),
                "facility": {"id": ACTIVITY_FACILITY},
                "patient": {"id": self.patient},
            },
        }
        self.reports: list[dict[str, Any]] = []
        definitions = {
            d["slug"]: d for d in self.panel["observation_result_requirements"]
        }
        remote = self.remote
        remote.facility, remote.username = ACTIVITY_FACILITY, "bridge"
        remote.label.side_effect = lambda code: (
            ("found", (self.order, self.tube)) if code == "1960" else ("missing", None)
        )
        remote.order.side_effect = lambda pk: (
            self.order if str(pk) == self.order["id"] else None
        )
        remote.panel.side_effect = lambda order: self.panel
        remote.reports.side_effect = lambda patient, order_id: [
            {k: r[k] for k in ("id", "status", "note", "modified_date")}
            for r in self.reports
        ]
        remote.report.side_effect = lambda patient, pk: next(
            (r for r in self.reports if r["id"] == str(pk)), None
        )

        def create_report(patient, body):
            self.reports.append(
                {
                    "id": str(uuid4()),
                    "status": body["status"],
                    "note": body["note"],
                    "modified_date": "2026-12-08T09:10:00+05:30",
                    "service_request": {"id": body["service_request"]},
                    "encounter": self.order["encounter"],
                    "created_by": {"username": "bridge"},
                    "observations": [],
                }
            )

        def add_observation(patient, report, body):
            target = next(r for r in self.reports if r["id"] == str(report))
            target["observations"].append(
                {
                    **body["observation"],
                    "id": str(uuid4()),
                    "observation_definition": {
                        "id": definitions[body["observation_definition"]]["id"]
                    },
                    "created_by": {"username": "bridge"},
                    "updated_by": {"username": "bridge"},
                }
            )

        remote.create_report.side_effect = create_report
        remote.add_observation.side_effect = add_observation
        self.enterContext(
            patch("standalone.clinical_results.scoped", return_value=remote)
        )
        self.enterContext(patch.dict(os.environ, {"CARE_LOCATION_IDS": self.location}))

    def receive(self, values):
        source = {
            "comparator": "",
            "reference_range": "",
            "flags": "N",
            "status": "F",
            "instrument_time": "2026-12-08T09:05:00+05:30",
            "value_type": "numeric",
        }
        parsed = {
            "work_id": None,
            "work_version": None,
            "message_id": str(uuid4()),
            "run_id": "1960:20261208090500",
            "accession": "1960",
            "specimen_type": "LP15247-7",
            "sample_kind": "patient",
            "analytes": [
                {**source, "code": code, "value": value, "unit": unit}
                for code, value, unit in values
            ],
        }
        receipt = Receipt.objects.create(
            device=self.device,
            profile=self.device.profile,
            edge_id=uuid4(),
            wire=b"synthetic",
            digest=parsed["message_id"],
            captured_at=timezone.now(),
        )
        with patch("standalone.models.parse_result", return_value=parsed):
            return process_receipt(receipt.pk), receipt

    def test_differential_round_trips_as_one_observation_with_components(self):
        values = [("WBC", "10.7", "10*9/L")] + [
            (assay, str(10 + i), unit)
            for i, (_, _, assay, unit) in enumerate(self.PARTS)
        ]
        status, receipt = self.receive(values)
        self.assertEqual(status, "processed")
        self.assertEqual(self.remote.add_observation.call_count, 2)
        observations = {
            o["observation_definition"]["id"]: o
            for o in self.reports[0]["observations"]
        }
        self.assertEqual(observations[self.wbc["id"]]["value"]["value"], "10.7")
        self.assertNotIn("component", observations[self.wbc["id"]])
        diff = observations[self.diff["id"]]
        self.assertEqual(diff["value"], {})
        self.assertEqual(
            [
                (c["code"]["code"], c["value"]["value"], c["value"]["unit"]["code"])
                for c in diff["component"]
            ],
            [
                (code, str(10 + i), unit)
                for i, (code, _, _, unit) in enumerate(self.PARTS)
            ],
        )
        rows = SourceAnalyte.objects.filter(receipt=receipt)
        self.assertEqual(set(rows.values_list("disposition", flat=True)), {"posted"})
        self.assertEqual(
            set(rows.exclude(code="WBC").values_list("observation_id", flat=True)),
            {UUID(diff["id"])},
        )
        work = Assignment.objects.get(device=self.device)
        self.assertEqual(work.status, "completed")

    def test_missing_component_is_held_for_review_and_nothing_is_posted(self):
        values = [
            (assay, "1.0", unit) for _, _, assay, unit in self.PARTS if assay != "GRAN"
        ]
        status, receipt = self.receive(values)
        self.assertEqual(status, "review")
        self.remote.add_observation.assert_not_called()
        self.assertEqual(
            set(
                SourceAnalyte.objects.filter(receipt=receipt).values_list(
                    "disposition", flat=True
                )
            ),
            {"review"},
        )
