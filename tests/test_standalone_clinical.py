"""Stock HTTP and crash-recovery invariants independent of a live CARE installation."""

import hashlib
import json
import os
from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock, patch
from uuid import UUID, uuid4

import requests
from django.contrib.auth.models import Group
from django.db import connections
from django.test import SimpleTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient, APITransactionTestCase

from labconnect.protocol import ProtocolError, get_profile
from standalone.care_api import LOOKUP, Care, CareRefused, CareUnavailable, Credentials
from standalone.clinical import scoped as real_scoped
from standalone.clinical_models import SourceAnalyte
from standalone.clinical_results import (
    AUTO_NUMBERED,
    REJECTED,
    NeedsReview,
    _apply,
    _matching_report,
    process_receipt,
    retry_unknown_tube,
)
from standalone.models import (
    MIDDLEWARE_SEND,
    WRONG_HEADER,
    Assignment,
    Audit,
    Device,
    Issue,
    Receipt,
)
from standalone.operators import role_names
from standalone.tasks import reconcile
from tests.protocol._vectors import QUALITATIVE, qualitative_profile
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

    def test_patient_orders_are_listed_per_lab_location_not_by_encounter(self):
        care = Care()
        care.credentials.access = "A"
        location, patient, order = str(uuid4()), str(uuid4()), {"id": str(uuid4())}
        page = response(200, {"count": 1, "results": [order]})
        with (
            patch("standalone.care_api.scope_ids", return_value=([location], [])),
            patch.object(care.session, "request", return_value=page) as remote,
        ):
            self.assertEqual(care.orders_for_patient(patient), [order])
        params = remote.call_args.kwargs["params"]
        self.assertEqual((params["location"], params["patient"]), (location, patient))
        self.assertNotIn("encounter", params)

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

    def test_expired_token_403_is_renewed_once_through_refresh(self):
        care = Care()
        care.credentials.access, care.credentials.refresh = "A", "R"
        expired = {
            "detail": "Invalid Token, please relogin to continue",
            "code": "token_not_valid",
        }
        with patch.object(
            care.session,
            "request",
            side_effect=[
                response(403, expired),
                response(200, {"access": "B", "refresh": "R2"}),
                response(200, {"ok": True}),
            ],
        ) as remote:
            self.assertEqual(care.request("GET", care.core + "object/"), {"ok": True})
        self.assertEqual(
            [call.args[1].split("/api/v1/")[1] for call in remote.call_args_list],
            [care.core + "object/", "auth/token/refresh/", care.core + "object/"],
        )
        self.assertEqual(
            remote.call_args_list[2].kwargs["headers"], {"Authorization": "Bearer B"}
        )

    def test_permission_403_is_refused_without_renewal(self):
        care = Care()
        care.credentials.access, care.credentials.refresh = "A", "R"
        denied = response(
            403, {"detail": "You do not have permission to perform this action."}
        )
        proxy_page = response(403, {})
        proxy_page._content = b"<html>403 Forbidden</html>"
        for refusal in (denied, proxy_page):
            with (
                self.subTest(refusal.text),
                patch.object(care.session, "request", return_value=refusal) as remote,
                self.assertLogs("standalone.care_api", "WARNING"),
                self.assertRaises(CareRefused),
            ):
                care.request("GET", care.core + "object/")
            self.assertEqual(remote.call_count, 1)
        self.assertEqual(care.credentials.access, "A")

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
        refused = response(403, {})
        refused._content = f"<html>Blocked {order} SYNTH-12345 by WAF</html>".encode()
        refused.headers.update({"Server": "nginx", "Content-Type": "text/html"})
        with (
            patch("standalone.care_api._refusals_logged", {}),
            patch.object(care.session, "request", return_value=refused),
            self.assertLogs("standalone.care_api", "WARNING") as logs,
        ):
            for _ in range(2):
                with self.assertRaises(CareUnavailable) as failed:
                    care.request("GET", path)
        self.assertIn("HTTP 403", str(failed.exception.detail))
        # Who answered is logged once per window, without IDs or sample IDs.
        self.assertEqual(
            logs.output[0],
            "WARNING:standalone.care_api:CARE GET facility/{id}/service_request/{id}/ "
            "answered 403: server='nginx' via=None content-type='text/html' "
            "body='<html>Blocked {id} {n} by WAF</html>'",
        )
        self.assertEqual(len(logs.output), 3)
        self.assertIn(
            "GET facility/{id}/service_request/{id}/: HTTP 403", logs.output[1]
        )
        self.assertNotIn(order, "".join(logs.output))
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
        for expected, remote in [
            ("refused", [response(403, {})]),
            (
                "other_facility",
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
            ),
            ("order_unreadable", [response(200, scan), response(403, {})]),
            ("order_unreadable", [response(200, scan), response(404, {})]),
            (
                "mismatch",
                [
                    response(200, scan),
                    response(
                        200, {**order, "specimens": [{**scan, "id": str(uuid4())}]}
                    ),
                ],
            ),
            ("blocked", [response(200, {**scan, "accession_identifier": "OTHER"})]),
        ]:
            with (
                self.subTest(expected),
                patch.object(care.session, "request", side_effect=remote),
                self.assertLogs("standalone.care_api", "WARNING") as logs,
            ):
                self.assertEqual(care.label(accession), (expected, None))
            self.assertIn(expected, logs.output[-1])
            self.assertNotIn(accession, "".join(logs.output))
        with (
            patch.object(care.session, "request") as remote,
            self.assertLogs("standalone.care_api", "WARNING"),
        ):
            self.assertEqual(care.label("S-12"), ("short", None))
        remote.assert_not_called()
        duplicate = response(
            400,
            {"detail": "Multiple specimens found with the same accession identifier"},
        )
        with patch.object(care.session, "request", return_value=duplicate):
            self.assertEqual(care.label(accession), ("multiple", None))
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
            care.write_observations(uuid4(), uuid4(), [{}])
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
        self.care.write_observations.assert_not_called()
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
        self.care.write_observations.assert_not_called()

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
        order = {**self.order, "diagnostic_reports": [self.report]}
        found = _matching_report(self.care, order, anchor, marker)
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
                order = {**self.order, "diagnostic_reports": listing}
                _matching_report(self.care, order, anchor, marker)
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
        (self.order,) = self.stock_care("1960", self.panel)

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
            "run_id": self.tube["accession_identifier"] + ":20261208090500",
            "accession": self.tube["accession_identifier"],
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
        self.parsed = parsed
        with patch("standalone.models.parse_result", return_value=parsed):
            return process_receipt(receipt.pk), receipt

    def test_differential_round_trips_as_one_observation_with_components(self):
        values = [("WBC", "10.7", "10*9/L")] + [
            (assay, str(10 + i), unit)
            for i, (_, _, assay, unit) in enumerate(self.PARTS)
        ]
        status, receipt = self.receive(values)
        self.assertEqual(status, "processed")
        # The plain value and the differential's components go in one write.
        self.assertEqual(self.remote.write_observations.call_count, 1)
        self.assertEqual(len(self.remote.write_observations.call_args.args[2]), 2)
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

    def cbc(self):
        """Approve all 22 tests of the analyzer's CBC; returns their units."""
        units = {a["code"]: a["unit"] for a in get_profile("adx-heme-340-v1")["assays"]}
        tests = {
            code: self.observation(code, "urn-" + code, unit)
            for code, unit in units.items()
        }
        self.panel["observation_result_requirements"] = list(tests.values())
        chosen = self.selection(
            self.panel,
            overrides=[
                {"definition_id": d["id"], "source_code": code}
                for code, d in tests.items()
            ],
        )
        self.assertEqual(self.confirm(chosen).status_code, 200)
        Device.objects.filter(pk=self.device.pk).update(status="bench_verified")
        self.device.refresh_from_db()
        return units

    def http_care(self):
        """A real CARE client, through the real shared reads, talking to a fake CARE."""
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "CARE_API_URL": "https://care.example.test",
                    "CARE_SERVICE_USERNAME": "bridge",
                },
            )
        )
        care = Care()
        care.credentials.access = "A"
        care.session.request = self.serve
        self.requests: list[str] = []
        # The real client sends CARE only sample IDs of 5 characters or more.
        self.tube["accession_identifier"] = "SYN-1960"
        self.order["activity_definition"]["slug"] = self.panel["slug"]
        self.enterContext(patch("standalone.clinical.scoped", real_scoped))
        self.enterContext(patch("standalone.clinical_results.scoped", real_scoped))
        self.enterContext(patch("standalone.clinical.client", return_value=care))
        return care

    def serve(self, method, url, json=None, **options):
        path = url.split("/api/v1/", 1)[1]
        self.requests.append(path)
        return response(*self.route(method, path, json))

    def route(self, method, path, body):
        core = f"facility/{ACTIVITY_FACILITY}/"
        reports = f"patient/{self.patient}/diagnostic_report/"
        if path == core + "specimen/retrieve_by_accession_identifier/":
            sr = {"id": self.order["id"], "encounter": self.order["encounter"]}
            return 200, {**self.tube, "service_request": sr}
        if path == core + f"service_request/{self.order['id']}/":
            return 200, self.current_order(self.order)
        if path == core + f"activity_definition/{self.panel['slug']}/":
            return 200, self.panel
        if path == reports and method == "POST":
            return 200, self.remote.create_report.side_effect(self.patient, body)
        if path == reports:
            listed = self.current_order(self.order)["diagnostic_reports"]
            return 200, {"count": len(listed), "results": listed}
        report, _, action = path.removeprefix(reports).partition("/")
        if action == "upsert_observations/":
            # Like CARE: save in order, and keep what was saved when refusing a value.
            for observation in body["observations"]:
                if observation["observation"]["value"].get("value") == "666":
                    return 400, {"errors": [{"type": "validation_error", "msg": "No"}]}
                self.remote.write_observations.side_effect(
                    self.patient, report, [observation]
                )
            return 200, {"message": "Observations updated"}
        if path.startswith(reports) and not action:
            return 200, next(r for r in self.reports if r["id"] == report)
        raise AssertionError(f"Unexpected CARE call {method} {path}")

    def care_path(self, name):
        core = f"facility/{ACTIVITY_FACILITY}/"
        return {
            "lookup": core + "specimen/retrieve_by_accession_identifier/",
            "order": core + f"service_request/{self.order['id']}/",
            "test": core + f"activity_definition/{self.panel['slug']}/",
            "new report": f"patient/{self.patient}/diagnostic_report/",
        }.get(name) or f"patient/{self.patient}/diagnostic_report/{name}/"

    def test_one_cbc_result_takes_thirteen_care_requests(self):
        units = self.cbc()
        self.http_care()
        status, _ = self.receive([(code, "1.0", u) for code, u in units.items()])
        self.assertEqual(status, "processed")
        self.assertEqual(len(self.reports[0]["observations"]), 22)
        report = self.reports[0]["id"]
        # Check the values: sample (with its order) and test. Under the order lock:
        # check again, create the report and find it on the order, check again, then
        # send all 22 values in one upsert and read them back.
        self.assertEqual(
            self.requests,
            [
                self.care_path(name)
                for name in (
                    *("lookup", "order", "test"),
                    *("lookup", "order", "test"),
                    *("new report", "order", report),
                    *("lookup", "order"),
                    *(report + "/upsert_observations", report),
                )
            ],
        )

    def test_a_result_for_an_existing_report_takes_ten_care_requests(self):
        units = self.cbc()
        report = self.remote.create_report.side_effect(
            self.patient,
            {
                "status": "preliminary",
                "note": "Started in CARE",
                "service_request": self.order["id"],
            },
        )["id"]
        self.http_care()
        status, _ = self.receive([(code, "1.0", u) for code, u in units.items()])
        self.assertEqual(status, "processed")
        self.assertEqual(len(self.reports[0]["observations"]), 22)
        self.assertEqual(
            self.requests,
            [
                self.care_path(name)
                for name in (
                    *("lookup", "order", "test", report),
                    *("lookup", "order", "test", report),
                    *(report + "/upsert_observations", report),
                )
            ],
        )

    def test_a_value_care_refuses_holds_only_itself(self):
        units = self.cbc()
        self.http_care()
        refused = list(units)[10]
        status, receipt = self.receive(
            [
                (code, "666" if code == refused else "1.0", u)
                for code, u in units.items()
            ]
        )
        self.assertEqual(status, "review")
        rows = SourceAnalyte.objects.filter(receipt=receipt)
        self.assertEqual(rows.get(code=refused).reason, REJECTED)
        self.assertEqual(rows.filter(disposition="posted").count(), 21)
        # CARE kept the values before the refused one; none is sent twice.
        self.assertEqual(len(self.reports[0]["observations"]), 21)
        # Retry leaves the value CARE refused alone, with its reason.
        retry_unknown_tube(receipt.pk, any_reason=True)
        self.assertEqual(rows.get(code=refused).reason, REJECTED)

    def test_a_report_started_in_care_after_the_checks_gets_the_values(self):
        units = self.cbc()
        care = self.http_care()

        def start_report_then_serve(method, url, **options):
            answer = self.serve(method, url, **options)
            # Someone starts the report in CARE right after the checks read the order.
            if (
                url.endswith(f"/service_request/{self.order['id']}/")
                and not self.reports
            ):
                self.remote.create_report.side_effect(
                    self.patient,
                    {
                        "status": "preliminary",
                        "note": "Started in CARE",
                        "service_request": self.order["id"],
                    },
                )
            return answer

        care.session.request = start_report_then_serve
        status, _ = self.receive([(code, "1.0", u) for code, u in units.items()])
        self.assertEqual(status, "processed")
        self.assertEqual(len(self.reports), 1)
        self.assertEqual(len(self.reports[0]["observations"]), 22)

    def test_an_order_cancelled_after_the_checks_gets_no_values(self):
        units = self.cbc()
        care = self.http_care()

        def cancel_then_serve(method, url, **options):
            answer = self.serve(method, url, **options)
            # Cancelled in CARE right after the checks first read the order.
            if url.endswith(f"/service_request/{self.order['id']}/"):
                self.order["status"] = "revoked"
            return answer

        care.session.request = cancel_then_serve
        status, receipt = self.receive([(code, "1.0", u) for code, u in units.items()])
        self.assertEqual(status, "review")
        self.assertEqual(self.reports, [])
        self.assertEqual(
            set(
                SourceAnalyte.objects.filter(receipt=receipt).values_list(
                    "reason", flat=True
                )
            ),
            {
                "The CARE order or specimen changed before posting. Press Retry this sample now."
            },
        )

    def test_a_write_whose_answer_is_lost_is_never_sent_again(self):
        units = self.cbc()
        care = self.http_care()

        def save_then_lose_the_answer(method, url, **options):
            answer = self.serve(method, url, **options)
            if url.endswith("/upsert_observations/"):
                raise requests.Timeout()
            return answer

        care.session.request = save_then_lose_the_answer
        status, _ = self.receive([(code, "1.0", u) for code, u in units.items()])
        # The readback finds the values CARE saved; none is sent a second time.
        self.assertEqual(status, "processed")
        self.assertEqual(len(self.reports[0]["observations"]), 22)

    def test_missing_component_is_held_for_review_and_nothing_is_posted(self):
        values = [
            (assay, "1.0", unit) for _, _, assay, unit in self.PARTS if assay != "GRAN"
        ]
        status, receipt = self.receive(values)
        self.assertEqual(status, "review")
        self.remote.write_observations.assert_not_called()
        self.assertEqual(
            set(
                SourceAnalyte.objects.filter(receipt=receipt).values_list(
                    "disposition", flat=True
                )
            ),
            {"review"},
        )

    def test_unknown_tube_is_looked_up_again_with_back_off(self):
        self.tube_known = False
        status, receipt = self.receive([("WBC", "10.7", "10*9/L")])
        self.assertEqual(status, "review")
        receipt.refresh_from_db()
        self.assertEqual(receipt.metadata["tube_retries"], 1)
        self.assertGreater(receipt.metadata["retry_at"], timezone.now().isoformat())
        self.assertTrue(Issue.objects.filter(receipt=receipt, open=True).exists())

        retry = patch(
            "standalone.models.parse_result",
            return_value=self.parsed,
        )
        with retry:
            self.assertEqual(retry_unknown_tube(receipt.pk), "review")
        receipt.refresh_from_db()
        self.assertEqual(receipt.metadata["tube_retries"], 2)
        self.assertEqual(Issue.objects.filter(receipt=receipt).count(), 1)

        self.tube_known = True
        with retry:
            self.assertEqual(retry_unknown_tube(receipt.pk), "processed")
        receipt.refresh_from_db()
        self.assertNotIn("tube_retries", receipt.metadata)
        self.assertEqual(self.remote.write_observations.call_count, 1)
        self.assertFalse(Issue.objects.filter(receipt=receipt, open=True).exists())

    def test_unknown_tube_stops_retrying_after_a_day(self):
        self.tube_known = False
        _, receipt = self.receive([("WBC", "10.7", "10*9/L")])
        Receipt.objects.filter(pk=receipt.pk).update(
            received_at=timezone.now() - timedelta(hours=25)
        )
        with patch(
            "standalone.models.parse_result",
            return_value=self.parsed,
        ):
            self.assertEqual(retry_unknown_tube(receipt.pk), "review")
        receipt.refresh_from_db()
        self.assertNotIn("tube_retries", receipt.metadata)

    def test_each_lookup_failure_is_its_own_hold_reason(self):
        for status, retried in [
            ("absent", True),
            ("refused", True),
            ("other_facility", True),
            ("order_unreadable", True),
            ("mismatch", True),
            ("short", False),
        ]:
            with self.subTest(status):
                self.remote.label.side_effect = lambda code, s=status: (s, None)
                held, receipt = self.receive([("WBC", "10.7", "10*9/L")])
                self.assertEqual(held, "review")
                self.assertEqual(
                    SourceAnalyte.objects.get(receipt=receipt).reason, LOOKUP[status]
                )
                receipt.refresh_from_db()
                self.assertEqual("tube_retries" in receipt.metadata, retried)

    def test_worker_logs_a_failed_held_result_retry(self):
        self.tube_known = False
        _, receipt = self.receive([("WBC", "10.7", "10*9/L")])
        receipt.refresh_from_db()
        Receipt.objects.filter(pk=receipt.pk).update(
            metadata={**receipt.metadata, "retry_at": timezone.now().isoformat()}
        )
        with (
            patch("standalone.tasks.retry_unknown_tube", side_effect=RuntimeError),
            patch("standalone.tasks.reconcile_page"),
            self.assertLogs("standalone.tasks", "WARNING") as logs,
        ):
            reconcile()
        self.assertIn("Retrying a held result failed: RuntimeError", logs.output[0])

    def hold_short_label(self, values):
        self.actor.groups.add(
            Group.objects.get_or_create(name=role_names()["review"])[0]
        )
        found = self.remote.label.side_effect
        self.remote.label.side_effect = lambda code: ("short", None)
        status, receipt = self.receive(values)
        self.assertEqual(status, "review")
        receipt.refresh_from_db()
        # Not a reason the worker retries on its own.
        self.assertNotIn("tube_retries", receipt.metadata)
        self.remote.label.side_effect = found
        return receipt

    def retry(self, client=None):
        with patch("standalone.models.parse_result", return_value=self.parsed):
            return (client or self.client).post(
                self.base + f"clinical/samples/{self.device.pk}/retry/",
                {"accession": "1960"},
                format="json",
            )

    def test_retry_sample_posts_what_now_matches_and_keeps_the_rest_held(self):
        values = [("WBC", "10.7", "10*9/L")] + [
            (assay, "1.0", unit) for _, _, assay, unit in self.PARTS if assay != "GRAN"
        ]
        receipt = self.hold_short_label(values)
        Receipt.objects.filter(pk=receipt.pk).update(
            received_at=timezone.now() - timedelta(hours=25)
        )
        response = self.retry()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, {"posted": 1, "held": len(values) - 1})
        self.assertEqual(self.remote.write_observations.call_count, 1)
        self.assertEqual(
            SourceAnalyte.objects.get(receipt=receipt, code="WBC").disposition,
            "posted",
        )
        self.assertFalse(
            Issue.objects.filter(receipt=receipt, detail=LOOKUP["short"], open=True)
        )
        audit = Audit.objects.get(action="clinical.retry_sample")
        self.assertEqual(audit.actor, self.actor)
        self.assertEqual(
            audit.details,
            {"accession": "1960", "tried": len(values), "posted": 1, "held": 5},
        )

        # A repeat touches nothing already posted.
        self.assertEqual(self.retry().data, {"posted": 0, "held": len(values) - 1})
        self.assertEqual(self.remote.write_observations.call_count, 1)

    def test_retry_sample_refuses_while_one_is_running(self):
        self.hold_short_label([("WBC", "10.7", "10*9/L")])
        key = f"sample/{self.device.pk}/1960"
        other = connections.create_connection("default")
        try:
            with other.cursor() as cursor:
                cursor.execute(
                    "SELECT pg_advisory_lock(%s)",
                    [
                        int.from_bytes(
                            hashlib.sha256(key.encode()).digest()[:8],
                            "big",
                            signed=True,
                        )
                    ],
                )
            response = self.retry()
        finally:
            other.close()
        self.assertEqual(response.status_code, 409)
        self.remote.write_observations.assert_not_called()
        self.assertEqual(self.retry().data, {"posted": 1, "held": 0})

    def test_retry_sample_needs_review_permission_and_csrf(self):
        self.hold_short_label([("WBC", "10.7", "10*9/L")])
        self.actor.groups.set(
            [Group.objects.get_or_create(name=role_names()["read"])[0]]
        )
        self.assertEqual(self.retry().status_code, 403)
        self.actor.groups.set(
            [Group.objects.get_or_create(name=role_names()["review"])[0]]
        )
        browser = APIClient(enforce_csrf_checks=True)
        browser.force_login(self.actor)
        self.assertEqual(self.retry(browser).status_code, 403)
        self.remote.write_observations.assert_not_called()
        self.assertEqual(self.retry().status_code, 200)
        self.assertEqual(self.remote.write_observations.call_count, 1)

    def test_preview_says_why_reprocess_is_unavailable(self):
        receipt = self.hold_short_label([("WBC", "10.7", "10*9/L")])
        self.remote.label.side_effect = lambda code: ("absent", None)
        row = SourceAnalyte.objects.get(receipt=receipt)
        with patch("standalone.models.parse_result", return_value=self.parsed):
            case = self.client.get(self.base + f"clinical/cases/{row.pk}/").data
        self.assertFalse(case["can_reprocess"])
        self.assertEqual(case["reprocess_blocked"], LOOKUP["absent"])

    def test_changed_activity_names_the_change_once_per_activity(self):
        requirements = self.panel["observation_result_requirements"]
        requirements.remove(self.diff)
        requirements.append(self.observation("Plateletcrit", "urn-pct", "%"))
        for _ in range(2):
            status, receipt = self.receive([("WBC", "10.7", "10*9/L")])
            self.assertEqual(status, "review")
        self.assertEqual(
            SourceAnalyte.objects.get(receipt=receipt).reason,
            "The CBC test changed in CARE (observations added: Plateletcrit; "
            "removed: GRAN, GRAN_PER, LYM, LYM_PER, MID, MID_PER). "
            "Check and save its tests again: Settings, open the analyzer, step 3.",
        )
        changed = Issue.objects.filter(code="activity_changed", open=True)
        self.assertEqual(changed.count(), 1)
        self.assertEqual(changed.get().receipt, None)

    def test_header_reason_tells_a_middleware_send_from_a_wrong_setup(self):
        middleware = b"\x0bMSH|^~\\&|LAB_ANALYZER|LAB|LIS|HOSP|20261226101500||ORU^R01|7|P|2.3.1\rOBR|1\x1c\r"
        analyzer = middleware.replace(b"2.3.1\r", b"2.5||||0\r")
        for wire, reason in ((middleware, MIDDLEWARE_SEND), (analyzer, WRONG_HEADER)):
            receipt = Receipt.objects.create(
                device=self.device,
                profile=self.device.profile,
                edge_id=uuid4(),
                wire=wire,
                digest=str(uuid4()),
                captured_at=timezone.now(),
            )
            with patch(
                "standalone.models.parse_result",
                side_effect=ProtocolError("unsupported_header"),
            ):
                self.assertEqual(process_receipt(receipt.pk), "review")
            self.assertEqual(Issue.objects.get(receipt=receipt).detail, reason)

    def hold_absent(self, accession):
        self.tube_known = False
        self.tube["accession_identifier"] = accession
        return self.receive([("WBC", "10.7", "10*9/L")])[1]

    def test_consecutive_unknown_sample_ids_raise_one_auto_numbering_warning(self):
        warned = Issue.objects.filter(code="auto_numbered_ids", open=True)
        for accession in ("98806", "98807", "202612260004"):
            self.hold_absent(accession)
        self.assertFalse(warned.exists())
        for accession in ("98808", "98809"):
            self.hold_absent(accession)
        self.assertEqual(list(warned.values_list("detail", flat=True)), [AUTO_NUMBERED])

    def test_sample_page_shows_arrival_retries_and_the_last_care_answer(self):
        self.actor.groups.add(
            Group.objects.get_or_create(name=role_names()["review"])[0]
        )
        receipt = self.hold_absent("SYN-1960")
        (row,) = self.client.get(
            self.base + f"clinical/samples/{self.device.pk}/",
            {"accession": "SYN-1960"},
        ).data
        receipt.refresh_from_db()
        self.assertEqual(row["reason"], LOOKUP["absent"])
        self.assertEqual(row["last_lookup"], "No specimen with this sample ID (404)")
        self.assertEqual(row["retries"], 1)
        self.assertEqual(row["next_retry"], receipt.metadata["retry_at"])
        self.assertEqual(row["received_at"], receipt.received_at)

    def test_an_unmatched_test_and_a_missing_order_say_different_things(self):
        _, receipt = self.receive([("WBC", "10.7", "10*9/L"), ("MCV", "88", "fL")])
        reasons = dict(
            SourceAnalyte.objects.filter(receipt=receipt).values_list("code", "reason")
        )
        self.assertIn("has no CARE match", reasons["MCV"])
        self.order["status"] = "completed"
        _, receipt = self.receive([("WBC", "10.7", "10*9/L")])
        self.assertIn(
            "did not find one open order",
            SourceAnalyte.objects.get(receipt=receipt).reason,
        )

    def test_ignored_unmapped_test_is_kept_as_an_analyzer_record(self):
        url = self.base + f"devices/{self.device.pk}/ignore/"
        self.assertEqual(
            self.client.post(url, {"codes": ["NOT-SENT"]}, format="json").status_code,
            400,
        )
        response = self.client.post(url, {"codes": ["MCV", "WBC"]}, format="json")
        self.assertEqual(response.data, {"ignored_codes": ["MCV", "WBC"]})
        status, receipt = self.receive([("WBC", "10.7", "10*9/L"), ("MCV", "88", "fL")])
        self.assertEqual(status, "processed")
        rows = dict(
            SourceAnalyte.objects.filter(receipt=receipt).values_list(
                "code", "disposition"
            )
        )
        # A mapped test is never ignored.
        self.assertEqual(rows, {"WBC": "posted", "MCV": "not_ordered"})


class QualitativeValues(SimpleTestCase):
    """A unitless qualitative result posts as text to a text definition with no unit."""

    def row(self, value, flags=""):
        from types import SimpleNamespace

        return SimpleNamespace(
            code="MTB",
            receipt=SimpleNamespace(profile=QUALITATIVE),
            mapping=SimpleNamespace(unit="", component_code=""),
            source=dict(
                value=value, unit="", flags=flags, comparator="", value_type="text"
            ),
        )

    def test_text_posts_and_errors_are_held(self):
        from standalone.clinical_results import _value

        served = qualitative_profile()
        served.start()
        self.addCleanup(served.stop)
        text = {"title": "MTB", "permitted_data_type": "string"}
        self.assertEqual(
            _value(self.row("MTB DETECTED MEDIUM"), text),
            {"value": "MTB DETECTED MEDIUM"},
        )
        # The driver flags ERROR/INVALID/NO RESULT with A, which the profile does not approve.
        with self.assertRaises(NeedsReview):
            _value(self.row("ERROR", "A"), text)
        with self.assertRaises(NeedsReview):
            _value(
                self.row("MTB DETECTED"),
                {"title": "MTB", "permitted_data_type": "quantity"},
            )


class ResultTypeTable(SimpleTestCase):
    """One case per row of the analyzer value × CARE data type table that posts or holds."""

    def test_table(self):
        from standalone.result_types import UNIT_CHANGED, post_value

        def care(kind, unit=""):
            return {
                "permitted_data_type": kind,
                **({"permitted_unit": {"code": unit}} if unit else {}),
            }

        def sent(typ, value, unit="", comparator=""):
            return dict(value_type=typ, value=value, unit=unit, comparator=comparator)

        number = "CARE T takes only numbers, and the analyzer sent "
        by_hand = ". Enter it in CARE by hand, then dismiss it here."
        cases = [
            (
                care("quantity", "g/dL"),
                sent("numeric", "13.2", "g/dL"),
                {"value": "13.2", "unit": {"code": "g/dL"}},
            ),
            (care("decimal"), sent("numeric", "1.04"), {"value": "1.04"}),
            (care("integer"), sent("numeric", "12"), {"value": "12"}),
            (
                care("integer"),
                sent("numeric", "12.5"),
                "CARE T expects a whole number.",
            ),
            (
                care("quantity", "g/dL"),
                sent("numeric", "13", "g/L"),
                UNIT_CHANGED,
            ),
            (
                care("decimal"),
                sent("numeric", "13", "g/L"),
                UNIT_CHANGED,
            ),
            (
                care("string"),
                sent("numeric", "0.05", "ng/mL", "<"),
                {"value": "<0.05 ng/mL"},
            ),
            (
                care("text", "ng/mL"),
                sent("numeric", "1000", "ng/mL", ">"),
                {"value": ">1000"},
            ),
            (
                care("quantity", "ng/mL"),
                sent("numeric", "0.05", "ng/mL", "<"),
                number + "< or >" + by_hand,
            ),
            (care("text"), sent("numeric", "5.2", "mg/dL"), {"value": "5.2 mg/dL"}),
            (care("text", "mg/dL"), sent("numeric", "5.2", "mg/dL"), {"value": "5.2"}),
            (care("string"), sent("text", "1:80"), {"value": "1:80"}),
            (care("text"), sent("coded", "REACTIVE"), {"value": "REACTIVE"}),
            (
                care("integer"),
                sent("text", "POSITIVE"),
                number + "text" + by_hand,
            ),
            (
                care("string"),
                sent("missing", ""),
                "The analyzer sent no value. Check it before posting to CARE.",
            ),
        ] + [
            (
                care(kind),
                sent("text", "POSITIVE"),
                f"CARE T is {kind}; analyzer results post only to number or text observations.",
            )
            for kind in ("boolean", "choice", "date", "dateTime", "time", "structured")
        ]
        for target, source, expected in cases:
            with self.subTest(target=target, source=source):
                value, reason = post_value("T", target, source)
                self.assertEqual(value or reason, expected)
