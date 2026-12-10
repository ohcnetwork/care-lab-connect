"""Scoped and replay-safe mapping/release confirmations through the real HTML forms."""

from unittest.mock import patch
from uuid import uuid4

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core import signing
from django.test import Client, TestCase, override_settings
from rest_framework.test import APITestCase

from standalone.models import ActivityBinding, Device, Gateway, Mapping
from standalone.operators import role_names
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
        self.assertContains(response, "Mapping preview")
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
        self.url = f"/facilities/{FACILITY}?tab=machine-setup"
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
            self.assertContains(initial, "Review release of all activities")
            self.assertNotContains(initial, "Find CARE activities")
            self.assertEqual(
                self.post(action="review-requirements", revision="4").status_code, 400
            )
            review = self.post(action="review-release", revision="4")
        self.assertContains(review, "Remove all activities and stop automatic routing")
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
    url = f"/facilities/{ACTIVITY_FACILITY}?tab=machine-setup"

    def test_each_component_is_a_selectable_row_and_saves(self):
        self.results_only()
        diff = self.blood_count()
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
        self.assertContains(review, "Blood count — Platelets")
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
