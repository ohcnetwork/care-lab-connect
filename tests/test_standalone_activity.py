"""Atomic, facility-scoped activity approvals and catalog safety on PostgreSQL."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from threading import Barrier
from typing import Any
from unittest import TestCase
from unittest.mock import Mock, patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.db import connections
from django.test import override_settings
from rest_framework.test import APIClient, APITestCase, APITransactionTestCase

from standalone.activity_config import (
    activity_evidence,
    activity_mapping_ids,
    activity_slugs,
)
from standalone.models import ActivityBinding, Audit, Device, Gateway, Mapping
from standalone.operators import role_names

FACILITY = "aa21ad63-504c-4500-84a1-d7d368d46ee0"


class SetupActivities(TestCase):
    client: APIClient

    def setUp(self):
        self.actor = get_user_model().objects.create_user("approver")
        self.actor.groups.add(
            Group.objects.get_or_create(name=role_names()["approve"])[0]
        )
        self.client.force_authenticate(self.actor)
        gateway = Gateway.objects.create(
            tenant="configuration", facility_id=FACILITY, name="Test gateway"
        )
        self.device = Device.objects.create(
            gateway=gateway,
            name="CBC",
            profile="cbc-hl7-v1",
            mode="push",
            capabilities=["push", "results"],
            connection={},
        )
        self.base = f"/api/labconnect/v1/facilities/{FACILITY}/"
        self.path = self.base + f"devices/{self.device.pk}/activities/"
        self.specimen: dict[str, Any] = {
            "id": str(uuid4()),
            "title": "EDTA whole blood",
            "slug": "edta",
            "version": 0.1,
            "status": "active",
            "type_collected": {"system": "urn:test:specimens", "code": "EDTA"},
        }
        self.wbc = self.observation("White cells", "6690-2", "10*3/uL")
        self.hgb = self.observation("Haemoglobin", "718-7", "g/dL")
        self.panel = self.activity("cbc", [self.wbc])
        self.panels = {"cbc": self.panel}
        self.remote = Mock()
        self.remote.panel_by_slug.side_effect = self.panels.get
        self.remote.specimen_definition.side_effect = (
            lambda slug: self.specimen if slug == "edta" else None
        )
        self.remote.activities.return_value = [self.panel]
        self.remote.observation_definition.side_effect = lambda slug: next(
            (
                d
                for panel in self.panels.values()
                for d in panel["observation_result_requirements"]
                if d["slug"] == slug
            ),
            None,
        )
        self.scoped = self.enterContext(
            patch("standalone.clinical.scoped", return_value=self.remote)
        )

    def observation(self, title, code, unit):
        return {
            "id": str(uuid4()),
            "slug": title.lower().replace(" ", "-"),
            "title": title,
            "version": 1,
            "facility": {"id": FACILITY},
            "status": "active",
            "code": {"system": "http://loinc.org", "code": code},
            "permitted_data_type": "quantity",
            "permitted_unit": {"system": "http://unitsofmeasure.org", "code": unit},
        }

    # (component code, display, profile assay, unit); only HGB has a reference coding.
    PARTS = [
        ("718-7", "Hemoglobin", "HGB", "g/dL"),
        ("urn-plt", "Platelets", "PLT", "10*3/uL"),
    ]

    def blood_count(self):
        """A CARE definition that bundles several analyzer values as components."""
        d = self.observation("Blood count", "urn-count", "%")
        d.pop("permitted_unit")
        d["permitted_data_type"] = "string"
        d["component"] = [
            {
                "code": {"system": "http://loinc.org", "code": code, "display": name},
                "permitted_data_type": "quantity",
                "permitted_unit": {"system": "http://unitsofmeasure.org", "code": unit},
                "qualified_ranges": [],
            }
            for code, name, _, unit in self.PARTS
        ]
        return d

    def results_only(self):
        self.device.mode = "results"
        self.device.capabilities = ["results"]
        self.device.save()

    def activity(self, slug, requirements):
        return {
            "id": str(uuid4()),
            "slug": slug,
            "title": slug.upper(),
            "version": 0.1,
            "status": "active",
            "classification": "laboratory",
            "kind": "service_request",
            "specimen_requirements": [deepcopy(self.specimen)],
            "observation_result_requirements": requirements,
        }

    def selection(self, *panels, overrides=None):
        return {
            "activities": [{"id": p["id"], "slug": p["slug"]} for p in panels],
            "overrides": overrides or [],
        }

    def preview(self, selection):
        return self.client.post(self.path + "preview/", selection, format="json")

    def confirm(self, selection, preview=None):
        if preview is None:
            preview = self.preview(selection).json()
        return self.client.post(
            self.path,
            {
                **selection,
                "expected_revision": preview["expected_revision"],
                "preview_token": preview["preview_token"],
            },
            format="json",
        )


@override_settings(
    LABCONNECT_TENANT="configuration",
    LABCONNECT_FACILITY_ID=FACILITY,
    LABCONNECT_DEMO=True,
)
class ActivityApprovals(SetupActivities, APITestCase):
    def test_catalog_preview_approval_and_persistent_replay(self):
        catalog = self.client.get(self.base + "activities/?title=CBC")
        self.assertEqual(catalog.status_code, 200)
        self.remote.activities.assert_called_once_with("CBC")
        self.assertEqual(catalog.json()["results"][0]["id"], self.panel["id"])
        sel = self.selection(self.panel)
        preview = self.preview(sel).json()
        panel = preview["activities"][0]
        self.assertEqual(
            (panel["specimens"][0]["type"], panel["observations"][0]["source_code"]),
            ("EDTA", "WBC"),
        )
        self.assertEqual(preview["blockers"], [])
        self.assertFalse(Mapping.objects.exists())
        approved = self.confirm(sel, preview)
        self.assertEqual(approved.status_code, 200)
        self.assertEqual(approved.json()["activity_revision"], 1)
        self.assertEqual(self.confirm(sel, preview).json(), approved.json())
        self.assertEqual(self.confirm(sel).json(), approved.json())
        self.assertEqual(
            set(Mapping.objects.values_list("direction", flat=True)),
            {"result", "order"},
        )
        self.assertEqual(ActivityBinding.objects.count(), 1)
        self.assertEqual(Audit.objects.filter(action="activities_approved").count(), 1)
        self.device.refresh_from_db()
        self.assertEqual(activity_slugs(self.device), ["cbc"])
        self.assertEqual(
            len(activity_mapping_ids(self.device, self.panel, self.wbc["id"])), 2
        )
        self.assertEqual(
            self.client.get(self.base + "dashboard/").json()["devices"][0][
                "automation"
            ]["state"],
            "commissioning",
        )

    def test_scope_grant_and_catalog_identity(self):
        self.assertEqual(
            self.client.get(
                self.base.replace(FACILITY, str(uuid4())) + "activities/"
            ).status_code,
            403,
        )
        self.actor.groups.clear()
        self.assertEqual(self.preview(self.selection(self.panel)).status_code, 403)
        self.assertFalse(self.scoped.called)
        self.actor.groups.add(
            Group.objects.get_or_create(name=role_names()["approve"])[0]
        )
        invalid = self.selection({**self.panel, "id": str(uuid4())})
        self.assertEqual(self.preview(invalid).status_code, 400)
        self.wbc["facility"] = {"id": str(uuid4())}
        selected = self.selection(self.panel)
        self.assertEqual(self.confirm(selected).status_code, 400)
        self.assertFalse(ActivityBinding.objects.exists())

    def test_catalog_change_blocks_stale_confirmation_and_withholds_prior_binding(self):
        selected = self.selection(self.panel)
        stale = self.preview(selected).json()
        self.wbc["code"]["code"] = "not-qualified"
        self.assertEqual(self.confirm(selected, stale).status_code, 409)
        unresolved = self.preview(selected).json()
        self.assertTrue(unresolved["blockers"])
        self.assertEqual(self.confirm(selected, unresolved).status_code, 400)
        chosen = self.selection(
            self.panel,
            overrides=[{"definition_id": self.wbc["id"], "source_code": "WBC"}],
        )
        self.assertEqual(self.confirm(chosen).status_code, 200)
        self.device.refresh_from_db()
        self.assertTrue(activity_evidence(self.device, self.panel))
        self.specimen["type_collected"]["code"] = "SERUM"
        self.assertEqual(self.preview(chosen).status_code, 400)
        self.panel["specimen_requirements"] = [deepcopy(self.specimen)]
        self.assertIsNone(activity_evidence(self.device, self.panel))
        self.assertTrue(self.preview(chosen).json()["blockers"])

    def test_unrelated_edits_retain_generation_but_clear_and_readd_fence_old_work(self):
        selected = self.selection(self.panel)
        self.confirm(selected)
        self.device.refresh_from_db()
        first = activity_evidence(self.device, self.panel)
        more = self.activity("hgb", [self.hgb])
        self.panels["hgb"] = more
        second = self.confirm(self.selection(self.panel, more))
        self.assertEqual(second.json()["activity_revision"], 2)
        self.device.refresh_from_db()
        self.assertEqual(activity_evidence(self.device, self.panel), first)
        clear = self.confirm(self.selection())
        self.assertEqual(clear.json()["activities"], [])
        self.device.refresh_from_db()
        self.assertEqual(activity_slugs(self.device), [])
        self.assertIsNone(activity_evidence(self.device, self.panel))
        self.assertEqual(self.confirm(selected).status_code, 200)
        self.device.refresh_from_db()
        self.assertNotEqual(activity_evidence(self.device, self.panel), first)
        self.assertEqual(
            ActivityBinding.objects.filter(retired_at__isnull=False).count(), 2
        )

    def test_ambiguous_codes_and_unsupported_units_cannot_be_approved(self):
        alt = self.observation("Second count", "6690-2", "10*3/uL")
        self.panel["observation_result_requirements"].append(alt)
        self.assertEqual(self.confirm(self.selection(self.panel)).status_code, 400)
        self.assertFalse(Mapping.objects.exists())
        alt["permitted_unit"]["code"] = "10*6/uL"
        chosen = self.selection(
            self.panel, overrides=[{"definition_id": alt["id"], "source_code": "WBC"}]
        )
        self.assertEqual(self.confirm(chosen).status_code, 400)
        self.assertFalse(Mapping.objects.exists())

    def test_component_definition_maps_one_assay_per_component(self):
        self.results_only()
        diff = self.blood_count()
        self.panel["observation_result_requirements"].append(diff)
        rows = self.preview(self.selection(self.panel)).json()["activities"][0][
            "observations"
        ]
        parts = [r for r in rows if r["id"] == diff["id"]]
        self.assertEqual(
            [r["key"] for r in parts],
            [f"{diff['id']}|{code}" for code, *_ in self.PARTS],
        )
        # The reference coding auto-matches HGB; PLT needs a choice.
        self.assertEqual(
            [(r["component"], r["source_code"], r["status"]) for r in parts],
            [("718-7", "HGB", "matched"), ("urn-plt", "", "select")],
        )
        self.assertIn("PLT", parts[1]["choices"])
        self.assertNotIn("HGB", parts[1]["choices"])
        chosen = self.selection(
            self.panel,
            overrides=[
                {
                    "definition_id": diff["id"],
                    "component_code": code,
                    "source_code": assay,
                }
                for code, _, assay, _ in self.PARTS
            ],
        )
        self.assertEqual(self.preview(chosen).json()["blockers"], [])
        self.assertEqual(self.confirm(chosen).status_code, 200)
        self.assertEqual(
            dict(
                Mapping.objects.filter(definition_id=diff["id"]).values_list(
                    "source_code", "component_code"
                )
            ),
            {assay: code for code, _, assay, _ in self.PARTS},
        )
        self.assertFalse(Mapping.objects.filter(direction="order").exists())
        self.device.refresh_from_db()
        self.assertEqual(
            len(activity_mapping_ids(self.device, self.panel, diff["id"])),
            len(self.PARTS),
        )
        self.assertEqual(
            len(activity_mapping_ids(self.device, self.panel, self.wbc["id"])), 1
        )
        # Changing a component unit in CARE invalidates the saved approval.
        diff["component"][0]["permitted_unit"]["code"] = "mg/dL"
        self.assertIsNone(activity_evidence(self.device, self.panel))

    def test_component_definition_needs_results_only_machine(self):
        self.panel["observation_result_requirements"].append(self.blood_count())
        preview = self.preview(self.selection(self.panel)).json()
        self.assertEqual(len(preview["blockers"]), len(self.PARTS))
        self.assertIn("results-only machine", preview["blockers"][0])

    def test_new_devices_require_selection_and_legacy_devices_keep_prior_policy(self):
        self.assertIsNone(activity_evidence(self.device, self.panel))
        path = self.base + f"devices/{self.device.pk}/activate/"
        self.assertEqual(
            self.client.post(path, {"level": "simulated"}, format="json").status_code,
            400,
        )
        Device.objects.filter(pk=self.device.pk).update(activity_revision=None)
        self.device.refresh_from_db()
        self.assertEqual(activity_evidence(self.device, self.panel), "legacy")
        self.assertIsNone(activity_slugs(self.device))
        self.confirm(self.selection())
        self.device.refresh_from_db()
        self.assertEqual(activity_slugs(self.device), [])

    def test_prevents_conflicting_machine_and_revoked_gateway_reentry(self):
        selected = self.selection(self.panel)
        self.confirm(selected)
        original = self.device
        self.device = Device.objects.create(
            gateway=Gateway.objects.create(
                tenant="configuration", facility_id=FACILITY, name="Other floor"
            ),
            name="CBC 2",
            profile="cbc-hl7-v1",
            mode="query",
            capabilities=["query", "results"],
            connection={},
            activity_revision=None,
        )
        self.path = self.base + f"devices/{self.device.pk}/activities/"
        self.assertIsNone(activity_evidence(self.device, self.panel))
        preview = self.preview(selected).json()
        self.assertIn("Test gateway", preview["blockers"][0])
        self.assertEqual(self.confirm(selected, preview).status_code, 400)
        another = self.activity("other-panel", [self.wbc])
        self.panels["other-panel"] = another
        self.assertEqual(activity_evidence(self.device, another), "legacy")
        self.assertEqual(self.confirm(self.selection(another)).status_code, 200)
        self.actor.groups.add(
            Group.objects.get_or_create(name=role_names()["manage"])[0]
        )
        other_gateway = self.base + f"gateways/{original.gateway_id}/"
        self.assertEqual(
            self.client.post(other_gateway + "revoke/", {}, format="json").status_code,
            200,
        )
        self.assertEqual(self.confirm(selected).status_code, 200)
        self.assertEqual(
            self.client.post(other_gateway + "rotate/", {}, format="json").status_code,
            409,
        )
        self.path = self.base + f"devices/{original.pk}/activities/"
        self.assertEqual(self.confirm(self.selection()).status_code, 200)
        self.assertEqual(
            self.client.post(other_gateway + "rotate/", {}, format="json").status_code,
            200,
        )


@override_settings(
    LABCONNECT_TENANT="configuration",
    LABCONNECT_FACILITY_ID=FACILITY,
    LABCONNECT_DEMO=True,
)
class ConcurrentApprovalTests(SetupActivities, APITransactionTestCase):
    def test_competing_saves_after_both_previews_cannot_claim_the_same_activity(self):
        other = Device.objects.create(
            gateway=self.device.gateway,
            name="CBC 2",
            profile=self.device.profile,
            mode="query",
            capabilities=["query", "results"],
            connection={},
        )
        selected = self.selection(self.panel)
        proposals = []
        for device in (self.device, other):
            self.path = self.base + f"devices/{device.pk}/activities/"
            result = self.preview(selected).json()
            self.assertFalse(result["blockers"])
            proposals.append(
                (
                    self.path,
                    {
                        **selected,
                        "preview_token": result["preview_token"],
                        "expected_revision": 0,
                    },
                )
            )
        barrier = Barrier(2)
        actor = self.actor

        def save(proposal):
            try:
                client = APIClient()
                client.force_authenticate(actor)
                barrier.wait(timeout=5)
                return client.post(*proposal, format="json").status_code
            finally:
                connections.close_all()

        with ThreadPoolExecutor(2) as pool:
            self.assertEqual(sorted(pool.map(save, proposals)), [200, 409])
        self.assertEqual(
            ActivityBinding.objects.filter(retired_at__isnull=True).count(), 1
        )
