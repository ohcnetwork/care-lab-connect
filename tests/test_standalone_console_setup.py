"""Scoped and replay-safe mapping/release confirmations through the real HTML forms."""

import os
from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core import signing
from django.test import Client, SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.exceptions import ValidationError
from rest_framework.test import APITestCase, APITransactionTestCase

from standalone.care_api import order_scope
from standalone.clinical_models import TubeLink
from standalone.clinical_results import process_receipt
from standalone.edge_views import receive
from standalone.http import digest
from standalone.models import (
    ActivityBinding,
    Audit,
    Device,
    Gateway,
    Issue,
    Mapping,
    Receipt,
)
from standalone.operators import role_names
from standalone.tasks import reconcile
from standalone.templatetags.console_display import care_definition_url, care_link
from tests.test_standalone_activity import FACILITY as ACTIVITY_FACILITY
from tests.test_standalone_activity import SetupActivities

FACILITY = "b6728298-9524-45cc-a615-d40c3c90fbc3"


@override_settings(LABCONNECT_TENANT="setup-form", LABCONNECT_FACILITY_ID=FACILITY)
class SetupConfirmationTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("approver")
        self.user.groups.add(Group.objects.create(name=role_names()["approve"]))
        gateway = Gateway.objects.create(
            tenant="setup-form", facility_id=FACILITY, name="Setup gateway"
        )
        self.machine = Device.objects.create(
            gateway=gateway,
            activity_revision=4,
            name="CBC",
            profile="cbc-hl7-v1",
            mode="query",
            capabilities=["query", "results"],
            connection={},
        )
        self.browser = Client(enforce_csrf_checks=True)
        self.browser.force_login(self.user)
        self.url = (
            f"/facilities/{FACILITY}?tab=settings&machine={self.machine.pk}&step=3"
        )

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

    def test_mapping_history_names_the_care_test(self):
        definition = {"id": str(uuid4()), "title": "White cells"}
        for version, target in enumerate([definition["id"], uuid4()], 1):
            Mapping.objects.create(
                device=self.machine,
                source_code="WBC",
                specimen_type="EDTA",
                unit="10*3/uL",
                direction="result",
                method="",
                version=version,
                definition_id=target,
                coding_system="urn:ohc:lab-connect:cbc-hl7-v1",
                approved_by=self.user,
            )
        with patch("standalone.clinical.list_definitions", return_value=[definition]):
            page = self.browser.get(f"/facilities/{FACILITY}?tab=settings&matches=1")
        self.assertContains(
            page, '<td data-label="CARE test result">White cells</td>', html=True
        )
        self.assertContains(
            page,
            '<td data-label="CARE test result">CARE test not found</td>',
            html=True,
        )

    def test_revoked_gateway_allows_only_confirmed_release(self):
        self.machine.gateway.revoked = True
        self.machine.gateway.save(update_fields=["revoked"])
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
        self.url = f"/facilities/{ACTIVITY_FACILITY}?tab=settings&machine={self.device.pk}&step=3"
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
        # Matching and ignoring happen on one screen, saved by one button.
        self.assertContains(review, 'name="ignore" value="MCV"')
        self.assertNotContains(review, 'name="ignore" value="WBC"')
        self.assertContains(review, "Differential count — Mid cells %")
        choices = {
            name: assay
            for name, (_, _, assay, _) in zip(names, self.PARTS, strict=True)
        }
        saved = post(
            action="save-setup",
            review_state=review.context["review_state"],
            **{f"assay_{self.wbc['id']}": "WBC"},
            **choices,
            ignore=["MCV", "HCT"],
        )
        self.assertEqual(saved.status_code, 303)
        self.device.refresh_from_db()
        self.assertEqual(self.device.ignored_codes, ["HCT", "MCV"])
        self.assertEqual(
            Mapping.objects.filter(definition_id=diff["id"]).count(), len(self.PARTS)
        )
        page = browser.get(self.url)
        self.assertNotContains(page, "Save ignored tests")
        self.assertNotContains(page, "Keep the saved tests")
        self.assertContains(page, "Next step")
        again = post(action="review-requirements", revision="1", activity=option)
        self.assertContains(again, 'name="ignore" value="MCV" checked')


@override_settings(
    LABCONNECT_TENANT="configuration", LABCONNECT_FACILITY_ID=ACTIVITY_FACILITY
)
class TestCopyTests(SetupActivities, APITransactionTestCase):
    """Set-up steps 3–5 and test copies, from a stored AutoChem message."""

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
        orders = self.stock_care(self.SAMPLE, lft, kft)
        self.orders = dict(zip(("lft", "kft"), orders, strict=True))
        TubeLink.objects.create(
            facility_id=ACTIVITY_FACILITY,
            specimen_id=self.tube["id"],
            service_request_id=self.orders["kft"]["id"],
            accession=self.SAMPLE,
            approved_by=self.actor,
        )
        self.url = f"/facilities/{ACTIVITY_FACILITY}?tab=settings&machine={self.device.pk}&step=4"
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

    def page(self, step):
        self.remote.locations.return_value = []
        return self.browser.get(self.url.replace("step=4", f"step={step}"))

    def receipt(self, status, days=0, wire=ORIGINAL):
        item = Receipt.objects.create(
            device=self.device,
            profile=self.device.profile,
            edge_id=uuid4(),
            wire=wire,
            digest=uuid4().hex,
            captured_at=timezone.now(),
            status=status,
        )
        Receipt.objects.filter(pk=item.pk).update(
            received_at=timezone.now() - timedelta(days=days)
        )
        return item

    def test_step3_lists_unmatched_results_and_unreceived_tests(self):
        kft = ActivityBinding.objects.get(device=self.device, slug="kft")
        key = next(iter(kft.assays))
        kft.assays = {key: {**kft.assays[key], "source_code": "AST"}}
        kft.save(update_fields=["assays"])
        page = self.page(3)
        self.assertEqual(page.context["received_unmatched"], ["CREA"])
        [unreceived] = page.context["matched_unreceived"]
        self.assertEqual(unreceived["code"], "AST")
        [care] = unreceived["expects"]
        self.assertEqual(
            (care["activity"], care["title"], care["unit"], care["data_type"]),
            ("KFT", "Creatinine", "mg/dL", "quantity"),
        )
        self.assertEqual(care["specimens"][0]["type"], "SER")
        Device.objects.filter(pk=self.device.pk).update(ignored_codes=["CREA"])
        self.assertEqual(self.page(3).context["received_unmatched"], [])

    def test_step4_offers_any_recent_result_and_checks_it(self):
        Device.objects.filter(pk=self.device.pk).update(status="draft")
        live = self.receipt("processed")
        old = self.receipt("processed", days=15)
        page = self.page(4)
        offered = [r["id"] for r in page.context["test_receipts"]]
        self.assertEqual(offered, [live.pk, self.source.pk])
        self.assertNotIn(old.pk, offered)
        self.assertContains(page, "ALT, CREA · has all the tests still needed")
        checked = self.browser.post(
            self.url,
            {
                "action": "inspect-receipt",
                "machine": str(self.device.pk),
                "receipt_id": str(live.pk),
                "barcode": "AC4471",
                "connection_ok": "yes",
                "csrfmiddlewaretoken": self.browser.cookies[
                    settings.CSRF_COOKIE_NAME
                ].value,
            },
        )
        self.assertEqual(checked.status_code, 303)
        self.device.refresh_from_db()
        self.assertEqual(
            {a["code"] for a in self.device.commissioning["analytes"]}, {"ALT", "CREA"}
        )
        self.assertTrue(
            Audit.objects.filter(action="commissioning_test", subject=live.pk).exists()
        )
        self.assertNotContains(self.page(4), "has all the tests still needed")

    def test_mismatch_names_the_analyzer_test_actually_received(self):
        self.crea["permitted_unit"]["code"] = "umol/L"
        Receipt.objects.filter(pk=self.source.pk).update(
            received_at=timezone.now() - timedelta(days=20)
        )
        self.receipt(
            "processed", wire=self.ORIGINAL.replace(b"|10|CREATSR|", b"|26|CREA|")
        )
        preview = self.preview(self.selection(self.panels["kft"])).json()
        reason = preview["activities"][0]["observations"][0]["reason"]
        self.assertIn("analyzer CREA_2R sends mg/dL on SER", reason)
        self.assertNotIn("analyzer CREA sends", reason)

    def test_an_unusual_match_needs_a_tick_and_stays_visible(self):
        self.remote.locations.return_value = []
        url = self.url.replace("step=4", "step=3")

        def send(action, **data):
            token = self.browser.cookies[settings.CSRF_COOKIE_NAME].value
            data |= {"action": action, "machine": str(self.device.pk)}
            return self.browser.post(url, {**data, "csrfmiddlewaretoken": token})

        def review():
            listed = self.browser.get(url)
            page = send(
                "review-requirements",
                activity=[o["value"] for o in listed.context["options"]],
                revision=str(listed.context["machine"]["activity_revision"]),
            )
            rows = {
                o["title"]: o
                for a in page.context["plan"]["activities"]
                for o in a["observations"]
            }
            return page, rows

        def save(page, rows, confirm="", **picked):
            return send(
                "save-setup",
                review_state=page.context["review_state"],
                confirm_match=confirm,
                **{
                    "assay_" + r["key"]: picked.get(title, r["source_code"])
                    for title, r in rows.items()
                },
            )

        page, rows = review()
        self.assertContains(page, "Changes you save here are used for patient results")
        asked = save(page, rows, Creatinine="UREA")
        self.assertContains(asked, "UREA values are filed in CARE as Creatinine")
        self.assertContains(asked, "Not saved yet")
        self.assertEqual(review()[1]["Creatinine"]["source_code"], "CREA")
        asked = save(asked, rows, Creatinine="UREA")
        self.assertContains(asked, "Not saved yet")
        Issue.objects.create(
            device=self.device, code="activity_changed", detail="Changed.", open=True
        )
        saved = self.browser.get(
            save(asked, rows, "yes", Creatinine="UREA")["Location"]
        )
        self.assertContains(saved, "CBC is no longer live")
        self.assertFalse(Issue.objects.filter(open=True).exists())
        for step in (4, 5):
            self.assertContains(self.page(step), "UREA values are filed in CARE")
        with patch("standalone.clinical.list_definitions", return_value=[]):
            matches = self.browser.get(url + "&matches=1").context["history"]
        self.assertEqual(
            {m["source_code"] for m in matches if m["in_use"]}, {"ALT", "UREA"}
        )
        self.assertIn("CREA", {m["source_code"] for m in matches})
        page, rows = review()
        self.assertEqual(rows["Creatinine"]["source_code"], "UREA")
        self.assertEqual(save(page, rows, Creatinine="CREA").status_code, 303)
        # Two approved matches exist by now; the saved one is still the starting point.
        self.assertEqual(review()[1]["Creatinine"]["source_code"], "CREA")

    def test_step4_names_the_care_test_and_an_unreadable_result(self):
        kft = ActivityBinding.objects.get(device=self.device, slug="kft")
        Device.objects.filter(pk=self.device.pk).update(
            status="draft",
            commissioning={
                "connection_ok": True,
                "specimen_type": "SER",
                "analytes": [
                    {"code": "ALT", "unit": "U/L", "specimen": "SER"},
                    {"code": "CREA", "unit": "umol/L", "specimen": "SER"},
                ],
            },
        )
        self.assertContains(self.page(5), "CREA came in umol/L, but CARE Creatinine")
        kft.retired_at = timezone.now()
        kft.save(update_fields=["retired_at"])
        page = self.page(4)
        rows = page.context["machine"]["commissioning"]["analytes"]
        self.assertEqual([r["care_tests"] for r in rows], [["ALT"], []])
        self.assertNotContains(page, "could not read it")
        Issue.objects.create(
            device=self.device, code="commissioning_parse", detail="Cut short."
        )
        self.assertContains(self.page(4), "could not read it")
        self.receipt("commissioning")
        self.assertNotContains(self.page(4), "could not read it")

    def test_step5_names_each_untested_match_before_the_form(self):
        Device.objects.filter(pk=self.device.pk).update(
            status="draft",
            commissioning={
                "connection_ok": True,
                "specimen_type": "SER",
                "analytes": [{"code": "ALT", "unit": "U/L", "specimen": "SER"}],
            },
        )
        missing = (
            "No checked test sample has CREA (mg/dL, SER), matched to CARE Creatinine."
        )
        with override_settings(CARE_WEB_URL="https://care.example"):
            page = self.page(5)
        self.assertContains(page, missing)
        self.assertContains(
            page,
            f'href="https://care.example/facility/{ACTIVITY_FACILITY}/settings/'
            'observation_definitions/creatinine" target="_blank"',
        )
        self.assertNotContains(page, "ALT (U/L")
        refused = self.browser.post(
            self.url,
            {
                "action": "activate",
                "level": "simulated",
                "machine": str(self.device.pk),
                "csrfmiddlewaretoken": self.browser.cookies[
                    settings.CSRF_COOKIE_NAME
                ].value,
            },
        )
        self.assertContains(refused, missing, status_code=400)
        self.device.refresh_from_db()
        self.assertEqual(self.device.status, "draft")

    def test_unknown_sample_id_creates_nothing(self):
        self.assertEqual(self.send("NOT-IN-CARE").status_code, 400)
        self.assertEqual(self.send("TS-1").status_code, 400)
        self.assertEqual(Receipt.objects.count(), 1)
        self.remote.write_observations.assert_not_called()


@override_settings(LABCONNECT_FACILITY_ID=FACILITY)
class CareLinkTests(SimpleTestCase):
    def test_links_use_the_full_slug_and_need_care_web_url(self):
        with override_settings(CARE_WEB_URL="https://care.example/"):
            self.assertEqual(
                care_definition_url("activity", f"f-{FACILITY}-cbc test"),
                f"https://care.example/facility/{FACILITY}/settings/"
                f"activity_definitions/f-{FACILITY}-cbc%20test",
            )
            self.assertIn(
                'target="_blank" rel="noopener noreferrer"',
                care_link("specimen", "edta", "EDTA <blood>"),
            )
        with override_settings(CARE_WEB_URL=""):
            self.assertEqual(care_definition_url("observation", "wbc"), "")
            self.assertEqual(
                str(care_link("observation", "wbc", "<b>WBC</b>")), "<b>WBC</b>"
            )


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
        self.base = (
            f"/facilities/{ACTIVITY_FACILITY}?tab=settings&machine={self.device.pk}"
        )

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
