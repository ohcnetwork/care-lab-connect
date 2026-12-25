"""Upgrade a populated, pre-activity ledger keeping its evidence while its instruments wait for a test selection."""

import hashlib
from uuid import uuid4

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase, override_settings
from django.utils import timezone


@override_settings(LABCONNECT_DEMO=True)
class ActivitySelectionUpgradeTest(TransactionTestCase):
    def test_old_binding_and_custody_survive_and_new_machine_requires_configuration(
        self,
    ):
        executor = MigrationExecutor(connection)
        latest = executor.loader.graph.leaf_nodes("standalone")
        old = [("standalone", "0002_clinical_evidence")]
        executor.migrate(old)
        self.addCleanup(lambda: MigrationExecutor(connection).migrate(latest))
        previous = executor.loader.project_state(old).apps
        gateway = previous.get_model("standalone", "Gateway").objects.create(
            facility_id=uuid4(), tenant="migration-test", name="Laboratory gateway"
        )
        setup = {
            "gateway_id": gateway.pk,
            "profile": "cbc-hl7-v1",
            "mode": "query",
            "capabilities": ["query", "results"],
            "connection": {"test": "synthetic"},
        }
        machine = previous.get_model("standalone", "Device").objects.create(
            **setup, name="Existing analyzer", status="simulated"
        )
        payload = b"synthetic custody from the previous release"
        digest = hashlib.sha256(payload).hexdigest()
        receipt = previous.get_model("standalone", "Receipt").objects.create(
            device_id=machine.pk,
            profile=machine.profile,
            edge_id=uuid4(),
            wire=payload,
            digest=digest,
            captured_at=timezone.now(),
        )
        MigrationExecutor(connection).migrate(latest)
        from standalone.dashboard_views import automation_state
        from standalone.models import Device, Receipt

        upgraded = Device.objects.get(pk=machine.pk)
        self.assertEqual(upgraded.activity_revision, 0)
        self.assertEqual(automation_state(upgraded, []), "needs_activity")
        self.assertEqual(upgraded.status, "simulated")
        self.assertEqual(upgraded.connection, setup["connection"])
        preserved = Receipt.objects.get(pk=receipt.pk, device=upgraded)
        self.assertEqual(bytes(preserved.wire), payload)
        self.assertEqual(preserved.digest, digest)
        new = Device.objects.create(**setup, name="Additional analyzer")
        self.assertEqual(new.activity_revision, 0)
        self.assertFalse(new.activity_bindings.exists())
