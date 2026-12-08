"""Exercise the standalone worker and delivery ledger with real PostgreSQL approvals."""

import os
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import UUID, uuid4

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone

from standalone import clinical, services
from standalone.activity_config import panel_fingerprint
from standalone.care_api import CareUnavailable
from standalone.clinical_models import BenchRoute, ScanCursor
from standalone.clinical_results import NeedsReview, NotOrdered, _current_work, _match
from standalone.models import (
    ActivityBinding,
    Assignment,
    Attempt,
    Device,
    Gateway,
    Issue,
    Mapping,
)


@override_settings(LABCONNECT_DEMO=True, LABCONNECT_TENANT="activity-route")
class WorkerRoutingTests(TestCase):
    def setUp(self):
        self.facility, self.patient, self.encounter = (str(uuid4()) for _ in range(3))
        self.location = str(uuid4())
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "CARE_ENCOUNTER_IDS": self.encounter,
                    "CARE_LOCATION_IDS": self.location,
                    "CARE_ENCOUNTER_IDS_FILE": "",
                    "CARE_LOCATION_IDS_FILE": "",
                },
            )
        )
        self.user = get_user_model().objects.create_user("approver")
        self.gateway = Gateway.objects.create(
            tenant="activity-route", facility_id=self.facility, name="Local"
        )
        self.definition = {
            "id": str(uuid4()),
            "slug": "wbc",
            "status": "active",
            "version": 1,
            "code": {"code": "6690-2", "system": "http://loinc.org"},
            "permitted_data_type": "quantity",
            "permitted_unit": {
                "code": "10*3/uL",
                "system": "http://unitsofmeasure.org",
            },
            "facility": {"id": self.facility},
        }
        self.panel = {
            "id": str(uuid4()),
            "slug": "cbc",
            "status": "active",
            "version": 1,
            "classification": "laboratory",
            "kind": "service_request",
            "title": "CBC",
            "observation_result_requirements": [self.definition],
            "specimen_requirements": [
                {
                    "id": str(uuid4()),
                    "status": "active",
                    "type_collected": {"system": "urn:lab:specimen", "code": "EDTA"},
                }
            ],
        }
        self.other = {
            **self.panel,
            "id": str(uuid4()),
            "slug": "other",
            "title": "Other",
        }
        self.care = Mock(facility=self.facility)
        self.orders: dict[str, tuple] = {}
        self.panels = {p["id"]: p for p in [self.panel, self.other]}
        self.care.order.side_effect = lambda order_id: self.orders[str(order_id)][0]
        self.care.panel.side_effect = lambda order: self.panels[
            order["activity_definition"]["id"]
        ]
        self.care.tube.side_effect = lambda label: next(
            (
                entry
                for entry in self.orders.values()
                if entry[1]["accession_identifier"] == label
            ),
            None,
        )

        def lookup(label):
            found = self.care.tube(label)
            return ("found", found) if found else ("absent", None)

        self.care.label.side_effect = lookup
        self.care.discovery.side_effect = lambda slugs: {
            key
            for key, (order, _) in self.orders.items()
            if slugs is None or order["activity_definition"]["slug"] in slugs
        }
        self.enterContext(patch("standalone.clinical.client", return_value=self.care))
        self.device = self.machine("CBC")

    def machine(self, name, revision=1):
        return Device.objects.create(
            gateway=self.gateway,
            name=name,
            profile="cbc-hl7-v1",
            mode="push",
            capabilities=["push", "query", "results"],
            connection={},
            status="simulated",
            activity_revision=revision,
        )

    def binding(self, device, panel):
        ids = []
        for direction in ["order", "result"]:
            mapping, _ = Mapping.objects.get_or_create(
                device=device,
                definition_id=self.definition["id"],
                direction=direction,
                version=1,
                source_code="WBC",
                specimen_type="EDTA",
                method="",
                unit="10*3/uL",
                coding_system="urn:ohc:lab-connect:cbc-hl7-v1",
                approved_by=self.user,
            )
            ids.append(str(mapping.pk))
        return ActivityBinding.objects.create(
            device=device,
            activity_id=panel["id"],
            slug=panel["slug"],
            title=panel["title"],
            fingerprint=panel_fingerprint(panel),
            assays={self.definition["id"]: {"source_code": "WBC", "mapping_ids": ids}},
            revision=1,
            approved_by=self.user,
        )

    def place(self, panel, order_id=None):
        order_id = str(order_id or uuid4())
        label = "SYNTH-" + str(len(self.orders) + 1000)
        tube = {
            "id": str(uuid4()),
            "accession_identifier": label,
            "status": "available",
            "received_time": "2026-03-01T12:00:00Z",
            "specimen_type": {"system": "urn:lab:specimen", "code": "EDTA"},
        }
        order = {
            "id": order_id,
            "specimens": [tube],
            "status": "active",
            "intent": "order",
            "modified_date": "2026-03-01T11:00:00Z",
            "activity_definition": {"id": panel["id"], "slug": panel["slug"]},
            "encounter": {
                "id": self.encounter,
                "facility": {"id": self.facility},
                "patient": {"id": self.patient},
            },
        }
        self.orders[order_id] = order, tube
        return order, tube

    def test_worker_auto_routes_only_selected_activity_and_never_replays(self):
        selected = self.binding(self.device, self.panel)
        peer = self.machine("Different activity")
        self.binding(peer, self.other)
        order, tube = self.place(self.panel)
        self.place(self.other)
        cache: dict = {}
        clinical.reconcile_page(self.device, cache)
        clinical.reconcile_page(self.device, cache)
        self.care.discovery.assert_called_once_with(["cbc"])
        item = Assignment.objects.get(device=self.device)
        self.assertEqual(str(item.service_request_id), order["id"])
        self.assertEqual(item.mode, "push")
        self.assertEqual(item.assays[0]["activity_approval"], str(selected.pk))
        self.assertEqual(item.assays[0]["activity_definition_id"], self.panel["id"])
        claim = services.lease(self.device)
        self.assertEqual(claim.assignment_id, item.pk)
        self.assertTrue(services.confirm(self.device, claim))
        claim.refresh_from_db()
        self.assertFalse(services.confirm(self.device, claim))
        self.assertIsNone(services.lease(self.device))
        self.assertEqual(Attempt.objects.filter(assignment=item).count(), 1)
        # A second bench and an explicit per-tube route still cannot repeat work
        # already authorized for transmission on the first instrument.
        self.binding(peer, self.panel)
        BenchRoute.objects.create(
            facility_id=self.facility,
            service_request_id=order["id"],
            definition_id=self.definition["id"],
            specimen_id=tube["id"],
            device=peer,
            approved_by=self.user,
        )
        clinical.sync_device(peer, accession=tube["accession_identifier"])
        self.assertFalse(
            Assignment.objects.filter(
                device=peer, service_request_id=order["id"]
            ).exists()
        )

    def test_catalog_change_and_remove_reapprove_fence_claim_and_issued_work(self):
        approval = self.binding(self.device, self.panel)
        order, tube = self.place(self.panel)
        clinical.reconcile_page(self.device)
        original = Assignment.objects.get(device=self.device)
        claim = services.lease(self.device)
        self.panel["version"] = 2
        self.assertFalse(services.confirm(self.device, claim))
        original.refresh_from_db()
        self.assertEqual(original.status, "canceled")
        self.assertTrue(
            Issue.objects.filter(
                device=self.device, code="activity_changed", open=True
            ).exists()
        )
        self.panel["version"] = 1
        clinical.sync_device(self.device, accession=tube["accession_identifier"])
        claim = services.lease(self.device)
        self.assertTrue(services.confirm(self.device, claim))
        # Same stock panel, no worker tick between removal and re-approval.
        approval.retired_at = timezone.now()
        approval.save(update_fields=["retired_at"])
        next_binding = self.binding(self.device, self.panel)
        clinical.reconcile_page(self.device)
        original.refresh_from_db()
        self.assertEqual(original.status, "reconciliation")
        self.assertEqual(original.assays[0]["activity_approval"], str(next_binding.pk))
        self.assertIsNone(services.lease(self.device))
        self.assertEqual(
            Assignment.objects.filter(service_request_id=order["id"]).count(), 1
        )

    def test_unrelated_approvals_keep_in_flight_work_and_removed_panel_blocks_posting(
        self,
    ):
        approval = self.binding(self.device, self.panel)
        order, tube = self.place(self.panel)
        clinical.reconcile_page(self.device)
        work = Assignment.objects.get()
        claim = services.lease(self.device)
        self.assertTrue(services.confirm(self.device, claim))
        work.status = "acknowledged"
        work.save(update_fields=["status"])
        proposal = SimpleNamespace(
            assignment_id=work.pk,
            revision=work.revision,
            mapping=Mapping.objects.get(device=self.device, direction="result"),
        )
        proposal.mapping_id = proposal.mapping.pk
        self.binding(self.device, self.other)
        self.device.activity_revision += 1
        self.device.save(update_fields=["activity_revision"])
        clinical.reconcile_page(self.device)
        work.refresh_from_db()
        self.assertEqual(work.status, "acknowledged")
        self.assertEqual(work.revision, proposal.revision)
        _current_work(proposal, self.panel, tube, order)
        later = Mapping.objects.get(pk=proposal.mapping.pk)
        later.pk = None
        later.version += 1
        later.save()
        with self.assertRaisesMessage(NeedsReview, "mapping changed"):
            _current_work(proposal, self.panel, tube, order)
        approval.retired_at = timezone.now()
        approval.save(update_fields=["retired_at"])
        # Simulate an approval change between the previous clinical match and
        # the outbound POST, without any intervening worker sweep.
        with self.assertRaises(NeedsReview):
            _current_work(proposal, self.panel, tube, order)

    def test_new_empty_device_and_superseded_global_mapping_do_not_route(self):
        _, tube = self.place(self.panel)
        self.device.activity_revision = 0
        self.device.save(update_fields=["activity_revision"])
        clinical.sync_device(self.device, accession=tube["accession_identifier"])
        self.assertFalse(Assignment.objects.exists())
        self.device.activity_revision = 1
        self.device.save(update_fields=["activity_revision"])
        self.binding(self.device, self.panel)
        earlier = Mapping.objects.get(direction="order")
        earlier.pk = None
        earlier.version += 1
        earlier.save()
        clinical.reconcile_page(self.device)
        self.assertFalse(Assignment.objects.exists())
        self.assertTrue(
            Issue.objects.filter(code="missing_mapping", open=True).exists()
        )

    def test_legacy_peer_and_exact_specimen_coding(self):
        self.binding(self.device, self.panel)
        order, tube = self.place(self.panel)
        tube["specimen_type"]["system"] = "urn:unrelated:specimen"
        clinical.sync_device(self.device, accession=tube["accession_identifier"])
        self.assertFalse(Assignment.objects.exists())
        self.assertTrue(Issue.objects.filter(code="specimen_requirement").exists())
        tube["specimen_type"]["system"] = "urn:lab:specimen"
        legacy = self.machine("Migrated", revision=None)
        for row in Mapping.objects.filter(device=self.device):
            row.pk = None
            row.device = legacy
            row.save()
        clinical.sync_device(legacy, accession=tube["accession_identifier"])
        self.assertFalse(Assignment.objects.filter(device=legacy).exists())
        clinical.sync_device(self.device, accession=tube["accession_identifier"])
        self.assertEqual(Assignment.objects.get(device=self.device).status, "available")
        # A migrated machine may still use its approved mapping on another
        # activity which no configured instrument owns.
        _, other_tube = self.place(self.other)
        clinical.sync_device(legacy, accession=other_tube["accession_identifier"])
        self.assertEqual(Assignment.objects.get(device=legacy).status, "available")
        # An additional explicit owner requires an unambiguous bench route.
        duplicate = self.machine("Other configured CBC")
        self.binding(duplicate, self.panel)
        clinical.sync_device(self.device, accession=tube["accession_identifier"])
        self.assertEqual(Assignment.objects.get(device=self.device).status, "canceled")
        self.assertTrue(Issue.objects.filter(code="choose_route").exists())
        BenchRoute.objects.create(
            facility_id=self.facility,
            service_request_id=order["id"],
            definition_id=self.definition["id"],
            specimen_id=tube["id"],
            device=self.device,
            approved_by=self.user,
        )
        clinical.sync_device(self.device, accession=tube["accession_identifier"])
        self.assertEqual(Assignment.objects.get(device=self.device).status, "available")

    def test_on_demand_scan_confirm_and_clinical_post_check_order_scope(self):
        self.binding(self.device, self.panel)
        order, tube = self.place(self.panel)
        order["encounter"]["id"] = str(uuid4())
        order["encounter"]["current_location"] = {"id": self.location}
        order["healthcare_service"] = {"id": self.location}
        order["locations"] = [{"id": str(uuid4())}]
        clinical.sync_device(self.device, accession=tube["accession_identifier"])
        self.assertFalse(Assignment.objects.exists())
        order["locations"] = [{"id": self.location}]
        clinical.sync_device(self.device, accession=tube["accession_identifier"])
        work = Assignment.objects.get()
        claim = services.lease(self.device)
        order["locations"] = []
        self.assertFalse(services.confirm(self.device, claim))
        self.assertEqual(Assignment.objects.get(pk=work.pk).status, "canceled")
        order["encounter"]["id"] = self.encounter
        clinical.sync_device(self.device, accession=tube["accession_identifier"])
        work.refresh_from_db()
        self.assertEqual(work.status, "available")
        mapping = Mapping.objects.get(device=self.device, direction="result")
        proposal = SimpleNamespace(
            assignment_id=work.pk,
            revision=work.revision,
            mapping=mapping,
            mapping_id=mapping.pk,
        )
        _current_work(proposal, self.panel, tube, order)
        order["encounter"]["id"] = str(uuid4())
        with self.assertRaises(NeedsReview):
            _current_work(proposal, self.panel, tube, order)

    def test_full_panel_value_outside_the_order_is_set_aside(self):
        self.binding(self.device, self.panel)
        # The facility maps PLT on this machine, but the ordered panel has only WBC.
        Mapping.objects.create(
            device=self.device,
            definition_id=uuid4(),
            direction="result",
            version=1,
            source_code="PLT",
            specimen_type="EDTA",
            method="",
            unit="10*3/uL",
            coding_system="urn:ohc:lab-connect:cbc-hl7-v1",
            approved_by=self.user,
        )
        _, tube = self.place(self.panel)
        clinical.sync_device(self.device, accession=tube["accession_identifier"])
        self.assertTrue(Assignment.objects.filter(device=self.device).exists())

        def row(code, accession=tube["accession_identifier"], specimen="EDTA"):
            run = SimpleNamespace(
                device=self.device, accession=accession, specimen_type=specimen
            )
            return SimpleNamespace(run=run, code=code)

        with self.assertRaises(NotOrdered):
            _match(row("PLT"), {}, False)
        # An unmapped value or a specimen mismatch still needs review.
        for case in (row("RETIC"), row("PLT", specimen="SERUM")):
            with self.assertRaises(NeedsReview) as caught:
                _match(case, {}, False)
            self.assertNotIsInstance(caught.exception, NotOrdered)
        # So does a tube with no current work on this machine.
        _, bare = self.place(self.other)
        with self.assertRaises(NeedsReview) as caught:
            _match(row("PLT", accession=bare["accession_identifier"]), {}, False)
        self.assertNotIsInstance(caught.exception, NotOrdered)

    def test_unverifiable_accession_keeps_queue_and_blocks_transmission(self):
        self.binding(self.device, self.panel)
        self.place(self.panel)
        clinical.reconcile_page(self.device)
        work = Assignment.objects.get()
        self.care.label.side_effect = lambda _label: ("blocked", None)
        with self.assertRaises(CareUnavailable):
            services.lease(self.device)
        clinical.reconcile_page(self.device)
        unchanged = Assignment.objects.get(pk=work.pk)
        self.assertEqual(
            (unchanged.delivery_id, unchanged.status), (work.delivery_id, "available")
        )
        self.assertFalse(Attempt.objects.filter(assignment=work).exists())
        self.assertTrue(
            Issue.objects.filter(code="order_sync_failed", open=True).exists()
        )

    def test_poison_order_cannot_starve_fresh_work_or_cancel_prior_work(self):
        self.binding(self.device, self.panel)
        bad, tube = self.place(self.panel, UUID(int=1))
        clinical.sync_device(self.device, accession=tube["accession_identifier"])
        prior = Assignment.objects.get()
        good, _ = self.place(self.panel, UUID(int=2))

        def order_detail(order_id):
            if str(order_id) == bad["id"]:
                raise CareUnavailable()
            return self.orders[str(order_id)][0]

        self.care.order.side_effect = order_detail
        clinical.reconcile_page(self.device)
        self.assertEqual(
            Assignment.objects.get(pk=prior.pk).delivery_id, prior.delivery_id
        )
        self.assertTrue(
            Assignment.objects.filter(
                service_request_id=good["id"], status="available"
            ).exists()
        )
        issue = Issue.objects.get(code="order_sync_failed", open=True)
        self.assertIn(bad["id"], issue.detail)
        self.assertEqual(ScanCursor.objects.get(device=self.device).next_offset, 0)
        bad["status"] = "revoked"
        self.care.order.side_effect = lambda order_id: self.orders[str(order_id)][0]
        clinical.reconcile_page(self.device)
        issue.refresh_from_db()
        prior.refresh_from_db()
        self.assertFalse(issue.open)
        self.assertEqual(prior.status, "canceled")
