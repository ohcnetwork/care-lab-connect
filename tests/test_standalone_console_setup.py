"""Scoped and replay-safe mapping/release confirmations through the real HTML forms."""

import os
from typing import Any
from unittest.mock import patch
from uuid import uuid4

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core import signing
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.exceptions import ValidationError
from rest_framework.test import APITestCase, APITransactionTestCase

from standalone.care_api import order_scope
from standalone.clinical_models import TubeLink
from standalone.clinical_results import process_receipt
from standalone.edge_views import receive
from standalone.http import digest
from standalone.models import ActivityBinding, Audit, Device, Gateway, Mapping, Receipt
from standalone.operators import role_names
from standalone.tasks import reconcile
from tests.test_standalone_activity import FACILITY as ACTIVITY_FACILITY
from tests.test_standalone_activity import SetupActivities

FACILITY = "b6728298-9524-45cc-a615-d40c3c90fbc3"


@override_settings(LABCONNECT_TENANT="setup-form", LABCONNECT_FACILITY_ID=FACILITY)
class SetupConfirmationTests(TestCase):
    url = f"/facilities/{FACILITY}?tab=mapping-approvals"

    def setUp(self):
        self.user = get_user_model().objects.create_user("approver")
        self.user.groups.add(Group.objects.create(name=role_names()["approve"]))
        gateway = Gateway.objects.create(
            tenant="setup-form", facility_id=FACILITY, name="Legacy gateway"
        )
        self.machine = Device.objects.create(
            gateway=gateway,
            activity_revision=None,
            name="CBC",
            profile="cbc-hl7-v1",
            mode="query",
            capabilities=["query", "results"],
            connection={},
        )
        self.browser = Client(enforce_csrf_checks=True)
        self.browser.force_login(self.user)
        self.definitions = [
            {
                "id": str(uuid4()),
                "title": title,
                "slug": slug,
                "status": "active",
                "permitted_unit": {"code": "10*3/uL"},
            }
            for title, slug in [
                ("White cells", "wbc"),
                ("White cell alternative", "alt"),
            ]
        ]
        self.enterContext(
            patch("standalone.clinical.list_definitions", return_value=self.definitions)
        )
        self.enterContext(
            patch(
                "standalone.clinical.get_definition",
                side_effect=lambda _, identity: next(
                    d for d in self.definitions if d["id"] == str(identity)
                ),
            )
        )
        self.browser.get(self.url)

    def post(self, **data):
        return self.browser.post(
            self.url,
            {
                **data,
                "machine": str(self.machine.pk),
                "csrfmiddlewaretoken": self.browser.cookies[
                    settings.CSRF_COOKIE_NAME
                ].value,
            },
        )

    def review(self, definition):
        response = self.post(
            action="review-mapping",
            direction="result",
            source_code="WBC",
            definition_id=definition["id"],
        )
        self.assertContains(response, "Match preview")
        return response.context["mapping_review"], response.context["mapping"][
            "expected_version"
        ]

    def save(self, state):
        return self.post(action="save-mapping", mapping_review=state)

    def test_concurrent_first_approvals_and_exact_replay(self):
        first, first_version = self.review(self.definitions[0])
        other, other_version = self.review(self.definitions[1])
        self.assertEqual((first_version, other_version), (0, 0))
        self.assertEqual(self.save(first).status_code, 303)
        self.assertEqual(self.save(first).status_code, 303)
        self.assertEqual(self.save(other).status_code, 409)
        row = Mapping.objects.get(device=self.machine)
        self.assertEqual(
            (row.version, str(row.definition_id)), (1, self.definitions[0]["id"])
        )

    def test_confirmation_reads_key_outside_recent_dashboard_rows(self):
        first, _ = self.review(self.definitions[0])
        self.assertEqual(self.save(first).status_code, 303)
        Mapping.objects.bulk_create(
            [
                Mapping(
                    device=self.machine,
                    source_code="PLT",
                    specimen_type="EDTA",
                    unit="10*3/uL",
                    direction="result",
                    method="",
                    version=v,
                    definition_id=self.definitions[0]["id"],
                    coding_system="urn:ohc:lab-connect:cbc-hl7-v1",
                    approved_by=self.user,
                )
                for v in range(1, 151)
            ]
        )
        page = self.browser.get(self.url)
        self.assertFalse(
            any(
                row["source_code"] == "WBC"
                for row in page.context["dashboard"]["mappings"]
            )
        )
        update, version = self.review(self.definitions[1])
        self.assertEqual(version, 1)
        self.assertEqual(self.save(update).status_code, 303)
        self.assertEqual(self.save(update).status_code, 303)
        self.assertEqual(
            list(
                Mapping.objects.filter(device=self.machine, source_code="WBC")
                .order_by("version")
                .values_list("version", flat=True)
            ),
            [1, 2],
        )

    def test_revoked_gateway_allows_only_confirmed_release(self):
        self.url = f"/facilities/{FACILITY}?tab=facility-setup&machine={self.machine.pk}&step=3"
        self.machine.gateway.revoked = True
        self.machine.gateway.save(update_fields=["revoked"])
        self.machine.activity_revision = 4
        self.machine.save(update_fields=["activity_revision"])
        bound = ActivityBinding.objects.create(
            device=self.machine,
            activity_id=uuid4(),
            slug="cbc",
            title="CBC panel",
            fingerprint="f" * 64,
            assays={},
            revision=4,
            approved_by=self.user,
        )
        with patch(
            "standalone.activity_config.get_activities",
            side_effect=AssertionError("A revoked machine has no catalogue editor."),
        ):
            initial = self.browser.get(self.url)
            self.assertContains(initial, "Review release of all tests")
            self.assertNotContains(initial, "Find CARE tests")
            self.assertEqual(
                self.post(action="review-requirements", revision="4").status_code, 400
            )
            review = self.post(action="review-release", revision="4")
        self.assertContains(review, "Remove all tests and stop sending")
        state = review.context["review_state"]
        self.assertEqual(
            self.post(action="save-setup", review_state=state).status_code, 400
        )
        self.assertTrue(
            ActivityBinding.objects.filter(
                pk=bound.pk, retired_at__isnull=True
            ).exists()
        )
        for _ in range(2):
            self.assertEqual(
                self.post(
                    action="save-setup", review_state=state, confirm_release="yes"
                ).status_code,
                303,
            )
        bound.refresh_from_db()
        self.assertIsNotNone(bound.retired_at)
        self.machine.refresh_from_db()
        self.assertEqual(self.machine.activity_revision, 5)


@override_settings(
    LABCONNECT_TENANT="configuration", LABCONNECT_FACILITY_ID=ACTIVITY_FACILITY
)
class ComponentSetupFormTests(SetupActivities, APITestCase):
    def test_each_component_is_a_selectable_row_and_saves(self):
        self.results_only_adx()
        self.url = f"/facilities/{ACTIVITY_FACILITY}?tab=facility-setup&machine={self.device.pk}&step=3"
        diff = self.differential()
        self.panel["observation_result_requirements"].append(diff)
        browser = Client(enforce_csrf_checks=True)
        browser.force_login(self.actor)
        browser.get(self.url)
        token = browser.cookies[settings.CSRF_COOKIE_NAME].value

        def post(**data):
            return browser.post(
                self.url,
                {**data, "machine": str(self.device.pk), "csrfmiddlewaretoken": token},
            )

        option = signing.dumps(
            {k: self.panel[k] for k in ("id", "slug", "title")},
            salt="labconnect.console.activity",
            compress=True,
        )
        review = post(action="review-requirements", revision="0", activity=option)
        names = [f"assay_{diff['id']}|{code}" for code, *_ in self.PARTS]
        for name in names:
            self.assertContains(review, f'name="{name}"')
        self.assertContains(review, "Differential count — Mid cells %")
        choices = {
            name: assay
            for name, (_, _, assay, _) in zip(names, self.PARTS, strict=True)
        }
        changed = post(
            action="review-changes",
            review_state=review.context["review_state"],
            **{f"assay_{self.wbc['id']}": "WBC"},
            **choices,
        )
        self.assertEqual(changed.context["plan"]["blockers"], [])
        saved = post(
            action="save-setup",
            review_state=changed.context["review_state"],
            **{f"assay_{self.wbc['id']}": "WBC"},
            **choices,
        )
        self.assertEqual(saved.status_code, 303)
        self.assertEqual(
            Mapping.objects.filter(definition_id=diff["id"]).count(), len(self.PARTS)
        )
        page = browser.get(self.url)
        self.assertContains(page, 'name="ignore" value="MCV"')
        self.assertNotContains(page, 'name="ignore" value="WBC"')
        ignored = post(action="save-ignored", ignore=["MCV", "HCT"])
        self.assertEqual(ignored.status_code, 303)
        self.device.refresh_from_db()
        self.assertEqual(self.device.ignored_codes, ["HCT", "MCV"])
        self.assertContains(browser.get(self.url), 'name="ignore" value="MCV" checked')


@override_settings(
    LABCONNECT_TENANT="configuration", LABCONNECT_FACILITY_ID=ACTIVITY_FACILITY
)
class TestCopyTests(SetupActivities, APITransactionTestCase):
    """A stored AutoChem message replayed, de-identified, to a CARE test sample."""

    SAMPLE = "TS-90001"
    # Synthetic set-up message: made-up patient, LFT (ALT) and KFT (CREA) in one run.
    ORIGINAL = (
        b"\x0bMSH|^~\\&|E-LAB|ES-200|||20261208110202||ORU^R01|7|P|2.3.1||||0||UNICODE||\r"
        b"PID|1||MRN4471||Doe^Jane||19851001000000|F\r"
        b"PV1|1|Inpatient|Ward 3\r"
        b"OBR|1|AC4471|10|E-LAB^ES-200|N|20261208103253|20261208105253|||||||| Serum|||\r"
        b"OBX|1|NM|3|SGPT|35|U/L|0-40|N|||F||35|20261208105253|||\r"
        b"OBX|2|NM|10|CREATSR|1.42|mg/dL|0.6-1.3|H|||F||1.42|20261208105253|||\r"
        b"\x1c\r"
    )

    def setUp(self):
        super().setUp()
        self.actor.groups.add(
            Group.objects.get_or_create(name=role_names()["review"])[0]
        )
        self.device.profile = "adx-autochem-200-v1"
        self.device.mode = "results"
        self.device.capabilities = ["results"]
        self.device.save()
        self.specimen["type_collected"]["code"] = "SER"
        self.alt = self.observation("ALT", "1742-6", "U/L")
        self.crea = self.observation("Creatinine", "2160-0", "mg/dL")
        lft, kft = self.activity("lft", [self.alt]), self.activity("kft", [self.crea])
        self.panels.clear()
        self.panels.update(lft=lft, kft=kft)
        self.remote.activities.return_value = [lft, kft]
        self.assertEqual(self.confirm(self.selection(lft, kft)).status_code, 200)
        Device.objects.filter(pk=self.device.pk).update(status="bench_verified")
        self.source = Receipt.objects.create(
            device=self.device,
            profile=self.device.profile,
            edge_id=uuid4(),
            wire=self.ORIGINAL,
            digest="original",
            captured_at=timezone.now(),
            status="commissioning",
            metadata={"preview": {"accession": "AC4471"}},
        )
        location = str(uuid4())
        encounter = {
            "id": str(uuid4()),
            "facility": {"id": ACTIVITY_FACILITY},
            "patient": {"id": str(uuid4())},
        }
        self.tube = {
            "id": str(uuid4()),
            "accession_identifier": self.SAMPLE,
            "status": "available",
            "received_time": "2026-12-08T09:00:00+05:30",
            "specimen_type": {"system": "urn:test:specimens", "code": "SER"},
            "specimen_definition": {"id": self.specimen["id"]},
        }
        self.orders = {
            panel["slug"]: {
                "id": str(uuid4()),
                "status": "active",
                "intent": "order",
                "activity_definition": {"id": panel["id"]},
                "created_date": "2026-12-08T08:00:00+05:30",
                "modified_date": "2026-12-08T08:00:00+05:30",
                "locations": [{"id": location}],
                "specimens": [self.tube],
                "diagnostic_reports": [],
                "encounter": encounter,
            }
            for panel in (lft, kft)
        }
        TubeLink.objects.create(
            facility_id=ACTIVITY_FACILITY,
            specimen_id=self.tube["id"],
            service_request_id=self.orders["kft"]["id"],
            accession=self.SAMPLE,
            approved_by=self.actor,
        )
        self.reports: list[dict[str, Any]] = []
        by_id = {o["id"]: o for o in self.orders.values()}
        slugs = {d["slug"]: d for d in (self.alt, self.crea)}
        remote = self.remote
        remote.facility, remote.username = ACTIVITY_FACILITY, "bridge"
        remote.label.side_effect = lambda code: (
            ("found", (self.orders["lft"], self.tube))
            if code == self.SAMPLE
            else ("missing", None)
        )
        remote.order.side_effect = lambda pk: by_id.get(str(pk))
        remote.panel.side_effect = lambda order: next(
            p for p in (lft, kft) if p["id"] == order["activity_definition"]["id"]
        )
        remote.reports.side_effect = lambda patient, order_id: [
            {k: r[k] for k in ("id", "status", "note", "modified_date")}
            for r in self.reports
            if r["service_request"]["id"] == str(order_id)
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
                    "encounter": encounter,
                    "created_by": {"username": "bridge"},
                    "observations": [],
                }
            )
            # CARE lists each report on its order.
            by_id[body["service_request"]]["diagnostic_reports"].append(
                {
                    k: self.reports[-1][k]
                    for k in ("id", "status", "note", "modified_date")
                }
            )
            return self.reports[-1]

        def write_observations(patient, report, bodies):
            target = next(r for r in self.reports if r["id"] == str(report))
            for body in bodies:
                target["observations"].append(
                    {
                        **body["observation"],
                        "id": str(uuid4()),
                        "observation_definition": {
                            "id": slugs[body["observation_definition"]]["id"]
                        },
                        "created_by": {"username": "bridge"},
                        "updated_by": {"username": "bridge"},
                    }
                )
            return True

        remote.create_report.side_effect = create_report
        remote.write_observations.side_effect = write_observations
        self.enterContext(
            patch("standalone.clinical_results.scoped", return_value=remote)
        )
        self.enterContext(patch.dict(os.environ, {"CARE_LOCATION_IDS": location}))
        self.url = f"/facilities/{ACTIVITY_FACILITY}?tab=facility-setup&machine={self.device.pk}&step=4"
        self.browser = Client(enforce_csrf_checks=True)
        self.browser.force_login(self.actor)
        self.assertContains(self.browser.get(self.url), "Send a test copy")

    def send(self, sample_id):
        return self.browser.post(
            self.url,
            {
                "action": "test-copy",
                "machine": str(self.device.pk),
                "receipt_id": str(self.source.pk),
                "sample_id": sample_id,
                "csrfmiddlewaretoken": self.browser.cookies[
                    settings.CSRF_COOKIE_NAME
                ].value,
            },
        )

    def test_copy_posts_each_value_to_its_order_without_patient_details(self):
        self.assertEqual(self.send(self.SAMPLE).status_code, 303)
        copy = Receipt.objects.get(metadata__test_copy=True)
        wire = bytes(copy.wire)
        self.assertEqual(copy.status, "pending")
        self.assertEqual(copy.metadata["source_receipt"], str(self.source.pk))
        for kept_out in [
            b"Doe",
            b"Jane",
            b"MRN4471",
            b"AC4471",
            b"PV1",
        ]:
            self.assertNotIn(kept_out, wire)
        self.assertIn(b"\rPID|1\r", wire)
        self.assertTrue(
            Audit.objects.filter(action="test_copy_sent", subject=copy.pk).exists()
        )
        self.assertEqual(process_receipt(copy.pk), "processed")
        posted = {
            r["service_request"]["id"]: [
                (o["observation_definition"]["id"], o["value"]["value"])
                for o in r["observations"]
            ]
            for r in self.reports
        }
        self.assertEqual(
            posted,
            {
                self.orders["lft"]["id"]: [(self.alt["id"], "35")],
                self.orders["kft"]["id"]: [(self.crea["id"], "1.42")],
            },
        )
        self.source.refresh_from_db()
        self.assertEqual(self.source.status, "commissioning")

    def test_copy_posts_before_go_live_through_the_worker(self):
        Device.objects.filter(pk=self.device.pk).update(status="draft")
        self.assertEqual(self.send(self.SAMPLE).status_code, 303)
        reconcile()
        copy = Receipt.objects.get(metadata__test_copy=True)
        self.assertEqual(copy.status, "processed")
        self.assertEqual(len(self.reports), 2)
        # Only the copy posts: the analyzer's own receipts still wait for go-live.
        self.source.refresh_from_db()
        self.assertEqual(self.source.status, "commissioning")

    def test_gateway_cannot_mark_its_own_message_a_test_copy(self):
        with self.assertRaisesRegex(ValidationError, "reserved fields"):
            receive(
                self.device,
                {
                    "wire_b64": self.ORIGINAL,
                    "profile": self.device.profile,
                    "digest": digest(self.ORIGINAL),
                    "metadata": {"test_copy": True},
                },
            )

    def test_unknown_sample_id_creates_nothing(self):
        self.assertEqual(self.send("NOT-IN-CARE").status_code, 400)
        self.assertEqual(self.send("TS-1").status_code, 400)
        self.assertEqual(Receipt.objects.count(), 1)
        self.remote.write_observations.assert_not_called()


@override_settings(
    LABCONNECT_TENANT="configuration", LABCONNECT_FACILITY_ID=ACTIVITY_FACILITY
)
class OrderLocationTests(SetupActivities, APITestCase):
    def setUp(self):
        super().setUp()
        self.actor.groups.add(
            Group.objects.get_or_create(name=role_names()["manage"])[0]
        )
        self.haem, self.biochem = str(uuid4()), str(uuid4())
        self.remote.locations.return_value = [
            {"id": self.haem, "name": "Haematology Lab"},
            {"id": self.biochem, "name": "Biochemistry Lab"},
        ]
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "CARE_LOCATION_IDS": self.haem,
                    "CARE_ENCOUNTER_IDS": "",
                    "CARE_LOCATION_IDS_FILE": "",
                    "CARE_ENCOUNTER_IDS_FILE": "",
                },
            )
        )
        self.browser = Client(enforce_csrf_checks=True)
        self.browser.force_login(self.actor)
        self.base = f"/facilities/{ACTIVITY_FACILITY}?tab=facility-setup&machine={self.device.pk}"

    def save(self, *locations, encounters=""):
        self.browser.get(self.base + "&step=1")
        return self.browser.post(
            self.base + "&step=1",
            {
                "action": "order-locations",
                "machine": str(self.device.pk),
                "location": locations,
                "encounters": encounters,
                "csrfmiddlewaretoken": self.browser.cookies[
                    settings.CSRF_COOKIE_NAME
                ].value,
            },
        )

    def test_saved_locations_override_env_fallback(self):
        self.assertEqual(order_scope(), [("location", self.haem)])
        page = self.browser.get(self.base + "&step=1")
        self.assertContains(page, "Biochemistry Lab")
        self.assertEqual(
            [
                (loc["name"], loc["selected"])
                for loc in page.context["order_locations"]["locations"]
            ],
            [("Biochemistry Lab", False), ("Haematology Lab", True)],
        )
        self.assertEqual(self.save(str(uuid4())).status_code, 400)
        encounter = str(uuid4())
        self.assertEqual(self.save(self.biochem, encounters=encounter).status_code, 303)
        self.assertEqual(
            order_scope(), [("location", self.biochem), ("encounter", encounter)]
        )
        audit = Audit.objects.get(action="order_locations_changed")
        self.assertEqual(audit.details["locations"], [self.biochem])

    def test_malformed_machine_is_rejected(self):
        url = reverse("lc-locations", args=[ACTIVITY_FACILITY])
        for machine, status in (
            ("", 200),
            (self.device.pk, 200),
            (uuid4(), 404),
            ("not-an-id", 400),
        ):
            with self.subTest(machine=machine):
                self.assertEqual(
                    self.browser.get(url, {"machine": machine}).status_code, status
                )

    def test_mismatch_warning_appears_and_clears(self):
        self.panel["title"] = "LFT"
        self.panel["locations"] = [{"id": self.biochem, "name": "Biochemistry Lab"}]
        ActivityBinding.objects.create(
            device=self.device,
            activity_id=self.panel["id"],
            slug="cbc",
            title="LFT",
            fingerprint="f" * 64,
            assays={},
            revision=0,
            approved_by=self.actor,
        )
        warning = (
            "Orders for LFT go to Biochemistry Lab; this Lab Connect watches "
            "Haematology Lab."
        )
        for step in (3, 5):
            self.assertContains(self.browser.get(self.base + f"&step={step}"), warning)
        self.assertEqual(self.save(self.haem, self.biochem).status_code, 303)
        for step in (3, 5):
            self.assertNotContains(
                self.browser.get(self.base + f"&step={step}"), "Orders for LFT"
            )
