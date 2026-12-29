"""Atomic, facility-scoped activity approvals and catalog safety on PostgreSQL."""

import os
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
    MANUAL,
    activity_evidence,
    activity_mapping_ids,
    activity_slugs,
    covered_by_test,
    manual_definitions,
)
from standalone.models import (
    ActivityBinding,
    Audit,
    Device,
    Gateway,
    Mapping,
    SpecimenAlias,
)
from standalone.operators import role_names
from tests.protocol._vectors import QUALITATIVE, qualitative_profile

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
        self.remote.specimen_definition.side_effect = lambda slug: (
            self.specimen if slug == "edta" else None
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

    # (component code, display, ADX assay, unit); only LYM_PER and LYM have reference codings.
    PARTS = [
        ("736-9", "Lymphocytes %", "LYM_PER", "%"),
        ("urn-mid-per", "Mid cells %", "MID_PER", "%"),
        ("urn-gran-per", "Granulocytes %", "GRAN_PER", "%"),
        ("731-0", "Lymphocytes #", "LYM", "10*9/L"),
        ("urn-mid", "Mid cells #", "MID", "10*9/L"),
        ("urn-gran", "Granulocytes #", "GRAN", "10*9/L"),
    ]

    def differential(self):
        """A CARE definition that bundles the ADX differential as components."""
        d = self.observation("Differential count", "urn-diff", "%")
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

    def results_only_adx(self):
        self.device.profile = "adx-heme-340-v1"
        self.device.mode = "results"
        self.device.capabilities = ["results"]
        self.device.save()
        # The ADX profile reports staging CARE's Whole Blood code and counts in 10*9/L.
        for specimen in [self.specimen, *self.panel["specimen_requirements"]]:
            specimen["type_collected"]["code"] = "LP15247-7"
        self.wbc["permitted_unit"]["code"] = "10*9/L"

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

    def stock_care(self, accession, *panels):
        """Fake CARE with one collected tube ordered for each panel. It keeps posted reports."""
        location, self.patient = str(uuid4()), str(uuid4())
        self.tube = {
            "id": str(uuid4()),
            "accession_identifier": accession,
            "status": "available",
            "received_time": "2026-12-08T09:00:00+05:30",
            "specimen_type": dict(self.specimen["type_collected"]),
            "specimen_definition": {"id": self.specimen["id"]},
        }
        self.tube_known = True
        encounter = {
            "id": str(uuid4()),
            "facility": {"id": FACILITY},
            "patient": {"id": self.patient},
        }
        orders = [
            {
                "id": str(uuid4()),
                "status": "active",
                "intent": "order",
                "activity_definition": {"id": panel["id"]},
                "created_date": "2026-12-08T08:00:00+05:30",
                "modified_date": "2026-12-08T08:00:00+05:30",
                "locations": [{"id": location}],
                "specimens": [self.tube],
                "encounter": encounter,
            }
            for panel in panels
        ]
        self.reports: list[dict[str, Any]] = []
        remote = self.remote
        remote.facility, remote.username = FACILITY, "bridge"
        remote.label.side_effect = lambda code: (
            ("found", (self.current_order(orders[0]), self.tube))
            if self.tube_known and code == self.tube["accession_identifier"]
            else ("absent", None)
        )
        remote.order.side_effect = lambda pk: next(
            (self.current_order(o) for o in orders if o["id"] == str(pk)), None
        )
        remote.panel.side_effect = lambda order: next(
            p for p in panels if p["id"] == order["activity_definition"]["id"]
        )
        remote.reports.side_effect = lambda patient, order_id: self.listed(order_id)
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
            return self.reports[-1]

        def write_observations(patient, report, bodies):
            definitions = {
                d["slug"]: d["id"]
                for panel in panels
                for d in panel["observation_result_requirements"]
            }
            remote.report(patient, report)["observations"].extend(
                {
                    **body["observation"],
                    "id": str(uuid4()),
                    "observation_definition": {
                        "id": definitions[body["observation_definition"]]
                    },
                    "created_by": {"username": "bridge"},
                    "updated_by": {"username": "bridge"},
                }
                for body in bodies
            )
            return True

        remote.create_report.side_effect = create_report
        remote.write_observations.side_effect = write_observations
        self.enterContext(
            patch("standalone.clinical_results.scoped", return_value=remote)
        )
        self.enterContext(patch.dict(os.environ, {"CARE_LOCATION_IDS": location}))
        return orders

    def listed(self, order_id):
        return [
            {k: r[k] for k in ("id", "status", "note", "modified_date")}
            for r in self.reports
            if r["service_request"]["id"] == str(order_id)
        ]

    def current_order(self, order):
        return {**order, "diagnostic_reports": self.listed(order["id"])}


@override_settings(
    LABCONNECT_TENANT="configuration",
    LABCONNECT_FACILITY_ID=FACILITY,
    LABCONNECT_DEMO=True,
)
class ActivityApprovals(SetupActivities, APITestCase):
    def test_qualitative_text_definition_matches_unitless_assays(self):
        served = qualitative_profile()
        served.start()
        self.addCleanup(served.stop)
        self.device.profile = QUALITATIVE
        self.device.mode = "results"
        self.device.capabilities = ["results"]
        self.device.save()
        for specimen in [self.specimen, *self.panel["specimen_requirements"]]:
            specimen["type_collected"]["code"] = "SPT"
        mtb = self.observation("MTB result", "urn-mtb", "")
        mtb.pop("permitted_unit")
        mtb["permitted_data_type"] = "string"
        united = self.observation("MTB with unit", "urn-mtb-unit", "%")
        united["permitted_data_type"] = "string"
        self.panel["observation_result_requirements"] = [mtb, united]
        rows = {
            r["id"]: r
            for r in self.preview(self.selection(self.panel)).json()["activities"][0][
                "observations"
            ]
        }
        # A text definition with no unit is offered only the qualitative assays.
        self.assertEqual(
            (rows[mtb["id"]]["status"], rows[mtb["id"]]["choices"]),
            ("select", ["MTB", "MTB_TRACE", "RIF"]),
        )
        # Text with a unit takes only tests in that unit; this machine has none in %.
        self.assertEqual(rows[united["id"]]["status"], "conflict")

    def test_choices_follow_care_data_type_and_unit(self):
        def typed(kind, unit):
            d = self.observation(kind, "urn-" + kind, unit)
            d["permitted_data_type"] = kind
            if not unit:
                d.pop("permitted_unit")
            return d

        decimal, integer = typed("decimal", "g/dL"), typed("integer", "10*3/uL")
        string, choice = typed("string", ""), typed("choice", "")
        self.panel["observation_result_requirements"] = [
            self.wbc,
            decimal,
            integer,
            string,
            choice,
        ]
        rows = {
            r["id"]: r
            for r in self.preview(self.selection(self.panel)).json()["activities"][0][
                "observations"
            ]
        }
        self.assertEqual(rows[decimal["id"]]["choices"], ["HGB"])
        self.assertEqual(rows[integer["id"]]["choices"], ["WBC", "PLT"])
        # A text observation with no unit can take a numeric test; the unit goes in the text.
        self.assertEqual(rows[string["id"]]["choices"], ["WBC", "HGB", "PLT"])
        self.assertEqual(
            (rows[choice["id"]]["status"], rows[choice["id"]]["reason"]),
            (
                "conflict",
                "CARE choice is choice; analyzer results post only to number or text observations.",
            ),
        )
        # A plain number needs no note.
        self.assertEqual(rows[self.wbc["id"]]["reason"], "")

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
        self.results_only_adx()
        diff = self.differential()
        self.panel["observation_result_requirements"].append(diff)
        rows = self.preview(self.selection(self.panel)).json()["activities"][0][
            "observations"
        ]
        parts = [r for r in rows if r["id"] == diff["id"]]
        self.assertEqual(
            [r["key"] for r in parts],
            [f"{diff['id']}|{code}" for code, *_ in self.PARTS],
        )
        # Reference codings auto-match two components; the rest need a choice.
        self.assertEqual(
            {r["component"]: r["source_code"] for r in parts if r["source_code"]},
            {"736-9": "LYM_PER", "731-0": "LYM"},
        )
        self.assertEqual(
            {r["component"]: r["status"] for r in parts if not r["source_code"]},
            {
                "urn-mid-per": "select",
                "urn-gran-per": "select",
                "urn-mid": "select",
                "urn-gran": "select",
            },
        )
        self.assertIn("MID_PER", parts[1]["choices"])
        self.assertNotIn("MID", parts[1]["choices"])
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
            len(activity_mapping_ids(self.device, self.panel, diff["id"])), 6
        )
        self.assertEqual(
            len(activity_mapping_ids(self.device, self.panel, self.wbc["id"])), 1
        )
        # Changing a component unit in CARE invalidates the saved approval.
        diff["component"][0]["permitted_unit"]["code"] = "10*3/uL"
        self.assertIsNone(activity_evidence(self.device, self.panel))

    def test_component_definition_needs_results_only_machine(self):
        self.panel["observation_result_requirements"].append(self.differential())
        preview = self.preview(self.selection(self.panel)).json()
        self.assertEqual(len(preview["blockers"]), 6)
        self.assertIn("results-only machine", preview["blockers"][0])

    def test_new_devices_require_selection_before_activation(self):
        self.assertIsNone(activity_evidence(self.device, self.panel))
        path = self.base + f"devices/{self.device.pk}/activate/"
        self.assertEqual(
            self.client.post(path, {"level": "simulated"}, format="json").status_code,
            400,
        )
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
        )
        self.path = self.base + f"devices/{self.device.pk}/activities/"
        self.assertIsNone(activity_evidence(self.device, self.panel))
        preview = self.preview(selected).json()
        self.assertIn("Test gateway", preview["blockers"][0])
        self.assertEqual(self.confirm(selected, preview).status_code, 400)
        another = self.activity("other-panel", [self.wbc])
        self.panels["other-panel"] = another
        self.assertIsNone(activity_evidence(self.device, another))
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


@override_settings(
    LABCONNECT_TENANT="configuration",
    LABCONNECT_FACILITY_ID=FACILITY,
    LABCONNECT_DEMO=True,
)
class SiteChoices(SetupActivities, APITestCase):
    def test_not_from_this_machine_unblocks_a_calculated_row(self):
        ratio = self.observation("AG ratio", "1759-0", "{ratio}")
        self.panel["observation_result_requirements"].append(ratio)
        row = self.preview(self.selection(self.panel)).json()["activities"][0][
            "observations"
        ][1]
        self.assertEqual(row["status"], "conflict")
        self.assertIn(
            "CARE AG ratio expects {ratio} on EDTA whole blood (EDTA), "
            "and no test on this analyzer fits.",
            row["reason"],
        )
        picked = self.selection(
            self.panel,
            overrides=[{"definition_id": ratio["id"], "source_code": "WBC"}],
        )
        row = self.preview(picked).json()["activities"][0]["observations"][1]
        self.assertEqual(
            row["reason"],
            "CARE AG ratio expects {ratio} on EDTA whole blood (EDTA); analyzer WBC "
            "sends 10*3/uL on EDTA. Ask the person who manages tests in CARE about the unit, "
            "or choose Not from this machine.",
        )
        sel = self.selection(
            self.panel,
            overrides=[{"definition_id": ratio["id"], "source_code": MANUAL}],
        )
        preview = self.preview(sel).json()
        self.assertEqual(preview["blockers"], [])
        self.assertEqual(self.confirm(sel, preview).status_code, 200)
        binding = ActivityBinding.objects.get()
        self.assertEqual(binding.assays[ratio["id"]], {"manual": True})
        self.assertEqual(Mapping.objects.filter(definition_id=ratio["id"]).count(), 0)
        self.device.refresh_from_db()
        self.assertEqual(manual_definitions(self.device, self.panel), {ratio["id"]})
        # Reopening step 3 keeps the saved choice instead of matching it again.
        reopened = self.preview(self.selection(self.panel)).json()
        self.assertEqual(
            reopened["activities"][0]["observations"][1]["status"], "manual"
        )
        # "Not from this machine" can be undone: the analyzer tests stay on offer.
        by_hand = self.selection(
            self.panel,
            overrides=[{"definition_id": self.wbc["id"], "source_code": MANUAL}],
        )
        row = self.preview(by_hand).json()["activities"][0]["observations"][0]
        self.assertEqual((row["status"], row["choices"]), ("manual", ["WBC", "PLT"]))
        self.assertEqual(reopened["blockers"], [])
        tested = {
            "specimen_type": "EDTA",
            "analytes": [{"code": "WBC", "unit": "10*3/uL"}],
        }
        self.assertTrue(covered_by_test(tested, [binding.assays]))

    def test_all_manual_panel_is_blocked(self):
        sel = self.selection(
            self.panel,
            overrides=[{"definition_id": self.wbc["id"], "source_code": MANUAL}],
        )
        self.assertEqual(
            self.preview(sel).json()["blockers"], ["CBC has nothing from this machine."]
        )

    def test_facility_specimen_map(self):
        for spec in [self.specimen, *self.panel["specimen_requirements"]]:
            spec["type_collected"]["code"] = "119297000"
        sel = self.selection(self.panel)
        preview = self.preview(sel).json()
        spec = preview["activities"][0]["specimens"][0]
        self.assertEqual((spec["choosable"], spec["machine"]), (True, []))
        # Both sides: what CARE expects, and what the analyzer sends for that test.
        self.assertIn(
            "CARE White cells expects 10*3/uL on EDTA whole blood (119297000); "
            "analyzer WBC sends 10*3/uL on EDTA. Choose the analyzer specimen above",
            preview["blockers"][0],
        )
        self.assertEqual(preview["specimen_options"], ["EDTA"])
        sel["specimens"] = [{"care_code": "119297000", "specimen": "EDTA"}]
        preview = self.preview(sel).json()
        self.assertEqual(preview["blockers"], [])
        self.assertEqual(self.confirm(sel, preview).status_code, 200)
        self.assertEqual(SpecimenAlias.objects.get().care_code, "119297000")
        self.assertEqual(
            set(Mapping.objects.values_list("specimen_type", flat=True)), {"119297000"}
        )
        # Once saved, the next review needs no choice.
        again = self.preview(self.selection(self.panel)).json()
        self.assertEqual(again["activities"][0]["specimens"][0]["machine"], ["EDTA"])
        bad = {**sel, "specimens": [{"care_code": "x", "specimen": "SERUM"}]}
        self.assertEqual(self.preview(bad).status_code, 400)
