"""Assert external UUID binding, role isolation, custody and transitions on PostgreSQL."""

import base64
import hashlib
import io
import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.contrib.sessions.models import Session
from django.db import connections
from django.test import LiveServerTestCase, TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient, APITestCase

from labconnect.inputs import BenchEvidence
from labconnect.protocol import get_profile
from labconnect.site_config import main as site_config
from standalone import services
from standalone.models import (
    ActivityBinding,
    Assignment,
    Attempt,
    Audit,
    Device,
    Gateway,
    Issue,
    Receipt,
)
from standalone.operators import role_names

VECTORS = json.loads((Path(__file__).parent / "protocol/vectors/cbc.json").read_text())
FACILITY = "cf71c504-8999-44f2-8a5c-453dc6d24f37"


@override_settings(
    LABCONNECT_TENANT="control-test",
    LABCONNECT_FACILITY_ID=FACILITY,
    LABCONNECT_DEMO=True,
)
class StandaloneControlTests(APITestCase):
    base = f"/api/labconnect/v1/facilities/{FACILITY}/"
    profile = "cbc-hl7-v1"

    def setUp(self):
        self.operator = get_user_model().objects.create_user("operator")
        self.client.force_authenticate(self.operator)
        self.roles("manage", "review", "approve")
        self.edge = APIClient()
        self.enrollment = self.post("enroll/", {"name": "Test gateway"}).json()
        response = self.edge_post(
            "enroll", {"credential": self.enrollment["credential"]}
        )
        self.assertEqual(response.status_code, 200)
        self.token = response.json()["token"]
        self.gateway = Gateway.objects.get(pk=self.enrollment["gateway_id"])
        self.binding = {
            "gateway_id": str(self.gateway.pk),
            "name": "CBC",
            "profile": self.profile,
            "mode": "query",
            "capabilities": ["results", "push", "query"],
            "connection": {
                "transport": "mllp",
                "listen": "127.0.0.1:30010",
                "peer_ip": "127.0.0.1",
                "push_address": "127.0.0.1:30011",
            },
        }
        registered = self.post("devices/", self.binding)
        self.assertEqual(registered.status_code, 200)
        self.device = Device.objects.get(pk=registered.json()["id"])

    def roles(self, *names):
        self.operator.groups.set(
            [Group.objects.get_or_create(name=role_names()[role])[0] for role in names]
        )

    def post(self, path, data):
        return self.client.post(self.base + path, data, format="json")

    def edge_post(self, action, data, **headers):
        token = getattr(self, "token", "")
        return self.edge.post(
            f"/api/labconnect/v1/edge/{action}/",
            data,
            format="json",
            HTTP_AUTHORIZATION="Bearer " + token,
            **headers,
        )

    def envelope(self):
        raw = VECTORS["result"].encode()
        return {
            "device_id": str(self.device.pk),
            "edge_id": str(uuid4()),
            "profile": self.profile,
            "digest": hashlib.sha256(raw).hexdigest(),
            "wire_b64": base64.b64encode(raw).decode(),
            "captured_at": timezone.now().isoformat(),
            "metadata": {"transport": "mllp"},
        }

    def test_gateway_renewal_binds_tenant_facility_and_contract(self):
        self.assertEqual(
            self.edge_post(
                "enroll", {"credential": self.enrollment["credential"]}
            ).status_code,
            403,
        )
        with override_settings(LABCONNECT_FACILITY_ID=str(uuid4())):
            self.assertEqual(self.edge_post("config", {}).status_code, 403)
        with override_settings(LABCONNECT_TENANT="different"):
            self.assertEqual(self.edge_post("config", {}).status_code, 403)
        self.assertEqual(
            self.edge_post("lease", {"device_id": str(uuid4())}).status_code, 404
        )
        cfg = self.edge_post("config", {}).json()
        self.assertEqual([dev["id"] for dev in cfg["devices"]], [str(self.device.pk)])
        gate_path = f"gateways/{self.gateway.pk}/"
        renewed = self.post(gate_path + "rotate/", {}).json()
        self.assertEqual(self.edge_post("config", {}).status_code, 403)
        code = {"credential": renewed["credential"]}
        self.assertEqual(
            self.edge_post("enroll", code, HTTP_X_LABCONNECT_VERSION="2").status_code,
            400,
        )
        self.token = self.edge_post("enroll", code).json()["token"]
        self.assertEqual(self.post(gate_path + "revoke/", {}).status_code, 200)
        self.assertEqual(self.edge_post("config", {}).status_code, 403)
        self.assertEqual(Gateway.objects.get().token_digest, None)

    def test_strict_contract_rejections_leave_state_unchanged(self):
        malformed = self.post(
            f"devices/{self.device.pk}/pause/", {"paused": True, "reason": "ignored?"}
        )
        self.assertEqual(malformed.status_code, 400)
        self.assertIn("non_field_errors", malformed.json())
        self.device.refresh_from_db()
        self.assertFalse(self.device.paused)
        self.assertEqual(
            self.edge_post("config", {"facility": FACILITY}).status_code, 400
        )
        self.assertEqual(self.edge_post("config", ["different shape"]).status_code, 400)

    def test_receipt_custody_and_raw_access(self):
        body = self.envelope()
        first = self.edge_post("receipt", body)
        self.assertEqual(first.status_code, 200)
        receipt_id = first.json()["receipt_id"]
        self.assertEqual(self.edge_post("receipt", body).json(), first.json())
        self.assertEqual(
            self.edge_post("receipt", {**body, "metadata": {}}).status_code, 409
        )
        self.assertEqual(
            self.edge_post("receipt", {**body, "digest": "9" * 64}).status_code, 400
        )
        self.assertEqual(
            self.edge_post(
                "receipt", {**body, "metadata": {"preview": {}}}
            ).status_code,
            400,
        )
        self.assertEqual(Receipt.objects.count(), 1)
        self.roles("read")
        path = self.base + f"receipts/{receipt_id}/raw/"
        snapshot = self.client.get(self.base + "dashboard/")
        self.assertEqual(snapshot.status_code, 200)
        self.assertNotIn("wire_b64", snapshot.content.decode())
        self.assertEqual(self.client.get(path).status_code, 403)
        self.assertEqual(self.post("devices/", self.binding).status_code, 403)
        self.roles("approve")
        raw = self.client.get(path)
        self.assertEqual(raw.json()["wire_b64"], body["wire_b64"])
        self.assertIn("no-store", raw["Cache-Control"])
        audit = Audit.objects.get(action="raw_evidence_read", subject=receipt_id)
        self.assertEqual(audit.actor, self.operator)

    def test_activation_requires_a_matching_test_and_selected_activities(self):
        test_run = self.edge_post("receipt", self.envelope()).json()
        path = f"devices/{self.device.pk}/"
        commission = {
            "receipt_id": test_run["receipt_id"],
            "barcode": "LC-00031",
            "connection_ok": True,
        }
        self.assertEqual(
            self.post(
                path + "commission/", {**commission, "barcode": "other"}
            ).status_code,
            400,
        )
        preview = self.post(path + "commission/", commission).json()
        self.assertEqual({item["code"] for item in preview["analytes"]}, {"WBC", "HGB"})
        self.roles("approve")

        def activate(level="simulated"):
            return self.post(path + "activate/", {"level": level})

        self.assertEqual(activate().status_code, 400)
        untested = {"source_code": "PLT", "unit": "10*3/uL", "specimen": "EDTA"}
        tested = {
            a["code"]: {
                "source_code": a["code"],
                "unit": a["unit"],
                "specimen": "EDTA",
            }
            for a in preview["analytes"]
        }
        binding = ActivityBinding.objects.create(
            device=self.device,
            activity_id=uuid4(),
            slug="cbc",
            title="CBC",
            fingerprint="f" * 64,
            assays={**tested, "PLT": untested},
            revision=1,
            approved_by=self.operator,
        )
        self.assertEqual(activate().status_code, 400)
        binding.assays = tested
        binding.save(update_fields=["assays"])
        with override_settings(LABCONNECT_DEMO=False):
            self.assertEqual(activate().status_code, 400)
        self.assertEqual(activate("bench_verified").status_code, 400)
        self.assertEqual(activate().json()["status"], "simulated")
        self.assertEqual(Audit.objects.get(action="activated").actor, self.operator)

    def test_test_runs_add_up_and_trace_hash_covers_them(self):
        first = self.envelope()
        second_raw = (
            VECTORS["result"]
            .replace("MSG-031", "MSG-032")
            .replace("OBX|2|NM|HGB||9.400|g/dL|12-16|L|||P|||20260415115230\r", "")
            .replace("<^0.30", "<^0.40")
            .encode()
        )
        second = {
            **self.envelope(),
            "digest": hashlib.sha256(second_raw).hexdigest(),
            "wire_b64": base64.b64encode(second_raw).decode(),
        }
        path = f"devices/{self.device.pk}/commission/"
        ids, values = [], []
        for body in (first, second):
            receipt = self.edge_post("receipt", body).json()["receipt_id"]
            ids.append(receipt)
            preview = self.post(
                path,
                {"receipt_id": receipt, "barcode": "LC-00031", "connection_ok": True},
            ).json()
            values.append({a["code"]: a["value"] for a in preview["analytes"]})
        # HGB stays from the first run; WBC is replaced by the re-run.
        self.assertEqual(set(values[1]), {"WBC", "HGB"})
        self.assertEqual(values[1]["HGB"], values[0]["HGB"])
        self.assertNotEqual(values[1]["WBC"], values[0]["WBC"])
        self.assertEqual(preview["receipt_ids"], ids)
        self.assertEqual(
            preview["trace_sha256"],
            hashlib.sha256(VECTORS["result"].encode() + second_raw).hexdigest(),
        )

    def test_connection_edit_moves_push_address_with_the_peer(self):
        path = f"devices/{self.device.pk}/connection/"
        self.assertEqual(
            self.post(path, {"connection": {"transport": "serial"}}).status_code, 400
        )
        self.assertEqual(
            self.post(path, {"connection": {"peer_ip": "not-an-ip"}}).status_code, 400
        )
        moved = self.post(path, {"connection": {"peer_ip": "192.0.2.7"}})
        self.assertEqual(moved.status_code, 200)
        self.assertEqual(
            moved.json()["connection"],
            {
                "transport": "mllp",
                "listen": "127.0.0.1:30010",
                "peer_ip": "192.0.2.7",
                "push_address": "192.0.2.7:30011",
            },
        )
        self.assertTrue(Audit.objects.filter(action="connection_changed").exists())
        self.roles("review")
        self.assertEqual(
            self.post(path, {"connection": {"peer_ip": "192.0.2.8"}}).status_code, 403
        )

    def test_program_path_is_optional_checked_and_clearable(self):
        path = f"devices/{self.device.pk}/connection/"
        for wrong in (
            "AutoChem.exe",
            "\\\\server\\share\\AutoChem.exe",
            "C:\\AutoChem\\AutoChem.lnk",
            "C:\\Auto|Chem.exe",
            "C:\\AutoChem.exe\n",
            7,
        ):
            refused = self.post(path, {"connection": {"program": wrong}})
            self.assertContains(refused, "full path on the lab PC", status_code=400)
        program = "C:\\Program Files (x86)\\AutoChem\\AutoChem.EXE"
        saved = self.post(path, {"connection": {"program": program}})
        self.assertEqual(saved.json()["connection"]["program"], program)
        beat = {"id": str(self.device.pk), "program": "closed"}
        config = self.edge_post("config", {"devices": [beat]}).json()
        self.assertEqual(config["devices"][0]["connection"]["program"], program)
        self.device.refresh_from_db()
        self.assertEqual(self.device.telemetry["program"], "closed")
        cleared = self.post(path, {"connection": {"program": ""}})
        self.assertNotIn("program", cleared.json()["connection"])
        self.device.refresh_from_db()
        self.assertNotIn("program", self.device.telemetry)

    def test_gateway_reports_listener_peer_and_timing(self):
        beat = {
            "id": str(self.device.pk),
            "listening": False,
            "last_error": "port_in_use",
            "refused_peer": "192.0.2.9",
            "max_response_ms": 41,
        }
        self.assertEqual(self.edge_post("config", {"devices": [beat]}).status_code, 200)
        self.device.refresh_from_db()
        self.assertEqual(self.device.telemetry["refused_peer"], "192.0.2.9")
        self.assertEqual(self.device.telemetry["max_response_ms"], 41)

    def test_restored_simulated_device_is_held_outside_demo(self):
        self.device.status = "simulated"
        self.device.save(update_fields=["status"])
        with override_settings(LABCONNECT_DEMO=False):
            config = self.edge_post("config", {}).json()
            self.assertTrue(config["devices"][0]["paused"])
            self.assertIsNone(
                self.edge_post("lease", {"device_id": str(self.device.pk)}).json()[
                    "assignment"
                ]
            )

    @patch("standalone.clinical.sync_device")
    def test_withdrawal_and_unknown_push_have_separate_ledger_outcomes(self, _sync):
        self.device.status = "simulated"
        self.device.save()
        assays = [{"code": "WBC", "specimen_type": "EDTA"}]
        order, tube = uuid4(), uuid4()
        work = services.revise_assignment(
            self.device, order, tube, "LC-00031", assays, "push"
        )
        dev = {"device_id": str(self.device.pk)}
        lease = self.edge_post("lease", dev).json()["assignment"]
        attempt = {**dev, "attempt_id": lease["attempt_id"]}
        services.revise_assignment(self.device, order, tube, "LC-00031", [], "push")
        self.assertFalse(self.edge_post("confirm", attempt).json()["authorized"])
        newer = services.revise_assignment(
            self.device, order, tube, "LC-00031", assays, "push"
        )
        self.assertEqual(work.pk, newer.pk)
        self.assertNotEqual(str(newer.delivery_id), lease["delivery_id"])
        claim = self.edge_post("lease", dev).json()["assignment"]
        payload = {**dev, "attempt_id": claim["attempt_id"]}
        self.assertTrue(self.edge_post("confirm", payload).json()["authorized"])
        self.assertFalse(self.edge_post("confirm", payload).json()["authorized"])
        Attempt.objects.filter(pk=claim["attempt_id"]).update(
            lease_until=timezone.now() - timedelta(seconds=1)
        )
        self.assertIsNone(self.edge_post("lease", dev).json()["assignment"])
        self.assertEqual(Assignment.objects.get().status, "unknown")
        self.assertTrue(Issue.objects.filter(assignment=work, open=True).exists())
        self.assertEqual(Attempt.objects.get(pk=claim["attempt_id"]).status, "unknown")
        self.assertEqual(
            self.post(
                f"assignments/{work.pk}/rerun/", {"reason": "Repeat"}
            ).status_code,
            409,
        )

    def assignment(self, mode="push"):
        Device.objects.filter(pk=self.device.pk).update(status="simulated")
        self.device.refresh_from_db()
        assays = [{"code": "WBC", "specimen_type": "EDTA"}]
        return services.revise_assignment(
            self.device, uuid4(), uuid4(), "LC-00031", assays, mode
        )

    @patch("standalone.clinical.sync_device")
    def test_push_outcome_is_checked_against_the_delivery_and_replays_once(self, _sync):
        work = self.assignment()
        dev = {"device_id": str(self.device.pk)}
        lease = self.edge_post("lease", dev).json()["assignment"]
        attempt = {**dev, "attempt_id": lease["attempt_id"]}
        self.assertTrue(self.edge_post("confirm", attempt).json()["authorized"])

        def outcome(state, wire):
            reply = base64.b64encode(wire.encode()).decode()
            return self.edge_post(
                "outcome", {**attempt, "outcome": state, "response_b64": reply}
            )

        ack = VECTORS["ack"].replace("work-31.2", f"{work.pk}.1")
        self.assertEqual(outcome("acknowledged", VECTORS["ack"]).status_code, 400)
        self.assertEqual(outcome("acknowledged", "not HL7").status_code, 400)
        self.assertEqual(outcome("rejected", ack).status_code, 400)
        self.assertEqual(outcome("sent", ack).status_code, 400)
        work.refresh_from_db()
        self.assertEqual(work.status, "transmitting")
        for _ in range(2):
            self.assertEqual(
                outcome("acknowledged", ack).json(), {"status": "acknowledged"}
            )
        self.assertEqual(outcome("unknown", ack).status_code, 409)
        work.refresh_from_db()
        self.assertEqual(work.status, "acknowledged")
        self.assertEqual(
            Audit.objects.filter(action="delivery_acknowledged").count(), 1
        )

    def amend(self, work, assays, mode="query"):
        services.revise_assignment(
            self.device,
            work.service_request_id,
            work.specimen_id,
            work.accession,
            assays,
            mode,
        )
        work.refresh_from_db()

    @patch("standalone.clinical.sync_device")
    def test_late_ack_closes_only_the_attempt_that_was_sent(self, _sync):
        work = self.assignment()
        attempt = services.lease(self.device)
        self.assertTrue(services.confirm(self.device, attempt))
        self.amend(work, [{"code": "HGB", "specimen_type": "EDTA"}])
        ack = VECTORS["ack"].replace("work-31.2", f"{work.pk}.1").encode()
        services.outcome(self.device, attempt, "acknowledged", ack)
        work.refresh_from_db()
        self.assertEqual(attempt.status, "acknowledged")
        self.assertEqual(attempt.assays[0]["code"], "WBC")
        self.assertEqual((work.status, work.revision), ("reconciliation", 2))

    def test_amended_order_drops_an_explicit_push(self):
        work = self.assignment("push")
        self.amend(work, [{"code": "HGB", "specimen_type": "EDTA"}])
        self.assertEqual(work.mode, "query")

    @patch("standalone.clinical.sync_device")
    def test_transport_evidence_can_arrive_after_expiry_but_not_change(self, _sync):
        self.assignment()
        attempt = services.lease(self.device)
        services.confirm(self.device, attempt)
        Attempt.objects.update(lease_until=timezone.now() - timedelta(seconds=1))
        services.expire_attempts(self.device)
        attempt.refresh_from_db()
        details = {
            "byte_count": len(attempt.wire),
            "expected_bytes": len(attempt.wire),
            "ack_class": "invalid_ack",
        }
        for _ in range(2):
            services.outcome(self.device, attempt, "unknown", b"partial", details)
        with self.assertRaises(services.Conflict):
            services.outcome(self.device, attempt, "unknown", b"other", details)
        self.assertEqual(bytes(attempt.response), b"partial")
        self.assertEqual(Audit.objects.get(action="transport_unknown").details, details)

    @patch("standalone.clinical.sync_device")
    @patch("standalone.clinical.resolve_accession", return_value="LC-00031")
    def test_rescan_repeats_the_same_work_until_it_is_withdrawn(self, _resolve, _sync):
        work = self.assignment("query")
        scan = VECTORS["query"].replace("LC-00031", "T-01").encode()
        first, (attempt,) = services.query(self.device, scan)
        services.outcome(self.device, attempt, "sent", b"")
        second, (again,) = services.query(self.device, scan)
        for reply in (first, second):
            self.assertIn(str(work.pk).encode(), reply)
        self.assertEqual(attempt.delivery_id, again.delivery_id)
        self.amend(work, [])
        self.assertEqual(work.status, "reconciliation")
        reply, attempts = services.query(self.device, scan)
        self.assertIn(b"QAK|TAG-04|NF", reply)
        self.assertFalse(attempts)

    def test_bench_evidence_binds_approver_firmware_directions_and_timing(self):
        profile, approver = get_profile(self.profile), uuid4()
        query = {"max_ms": 4000, "role": "tcp-client", "trace_sha256": "a" * 64}
        evidence = {
            "model": profile["model"],
            "firmware": profile["firmware"],
            "host_mode": "host bidirectional",
            "date": timezone.localdate().isoformat(),
            "approver": str(approver),
            "record": "urn:example:signed-bench-record",
            "sha256": "b" * 64,
            "directions": {"query": query},
        }
        context = {
            "approver_id": approver,
            "directions": ["query"],
            "profile": profile,
        }

        def valid(**changes):
            return BenchEvidence(
                data={**evidence, **changes}, context=context
            ).is_valid()

        self.assertTrue(valid())
        self.assertFalse(valid(firmware="unobserved"))
        self.assertFalse(valid(approver=str(uuid4())))
        self.assertFalse(valid(sha256=""))
        self.assertFalse(valid(directions={}))
        self.assertFalse(valid(directions={"query": {**query, "max_ms": 5001}}))

    def test_receipt_status_is_limited_to_the_receiving_device(self):
        receipt = self.edge_post("receipt", self.envelope()).json()
        body = {
            "device_id": str(self.device.pk),
            "receipt_id": receipt["receipt_id"],
        }
        self.assertEqual(self.edge_post("receipt-status", body).json(), receipt)
        other = Device.objects.create(
            gateway=self.gateway, name="Other", profile=self.profile, connection={}
        )
        self.assertEqual(
            self.edge_post(
                "receipt-status", {**body, "device_id": str(other.pk)}
            ).status_code,
            404,
        )

    def test_model_pause_and_analyzer_pause_are_independent(self):
        model, own = (
            f"profiles/{self.profile}/pause/",
            f"devices/{self.device.pk}/pause/",
        )
        self.assertEqual(
            self.post("profiles/unknown-v1/pause/", {"paused": True}).status_code, 400
        )

        def paused():
            return self.edge_post("config", {}).json()["devices"][0]["paused"]

        self.assertFalse(paused())
        self.assertEqual(
            self.post(model, {"paused": True}).json(),
            {"profile": self.profile, "paused": True},
        )
        self.assertTrue(paused())
        self.assertTrue(self.post(own, {"paused": True}).json()["paused"])
        self.post(model, {"paused": False})
        self.assertTrue(paused())
        self.assertFalse(self.post(own, {"paused": False}).json()["paused"])
        self.assertFalse(paused())
        self.assertEqual(
            Audit.objects.filter(action="profile_pause_changed").count(), 2
        )
        self.roles("review")
        self.assertEqual(self.post(model, {"paused": True}).status_code, 403)
        self.assertEqual(self.post(own, {"paused": True}).status_code, 403)

    @patch("standalone.clinical.sync_device")
    def test_refresh_reads_only_active_analyzers(self, sync):
        self.assertEqual(self.post("refresh/", {}).json(), {"refreshed": True})
        sync.assert_not_called()
        Device.objects.filter(pk=self.device.pk).update(status="simulated")
        self.assertEqual(self.post("refresh/", {}).status_code, 200)
        sync.assert_called_once_with(self.device)
        self.assertEqual(self.post("refresh/", {"extra": 1}).status_code, 400)
        self.roles("read")
        self.assertEqual(self.post("refresh/", {}).status_code, 403)
        sync.assert_called_once()

    @patch("standalone.clinical.sync_device")
    def test_send_queues_an_available_order_for_push(self, sync):
        work = self.assignment("query")
        dev = {"device_id": str(self.device.pk)}
        path = f"assignments/{work.pk}/send/"
        self.assertIsNone(self.edge_post("lease", dev).json()["assignment"])
        self.assertEqual(
            self.post(path, {}).json(),
            {"id": str(work.pk), "status": "available", "mode": "push"},
        )
        sync.assert_called_with(self.device, accession="LC-00031")
        self.assertEqual(
            Audit.objects.get(action="send", subject=work.pk).actor, self.operator
        )
        self.assertIsNotNone(self.edge_post("lease", dev).json()["assignment"])
        self.assertEqual(self.post(path, {}).status_code, 409)
        self.assertEqual(self.post(f"assignments/{uuid4()}/send/", {}).status_code, 404)


@override_settings(
    LABCONNECT_TENANT="control-test",
    LABCONNECT_FACILITY_ID=FACILITY,
    SESSION_COOKIE_SECURE=False,
    STATIC_URL="/static/",
    CSRF_COOKIE_SECURE=False,
)
class SiteManifestTests(LiveServerTestCase):
    def test_cli_binds_once_with_local_session_and_signs_out(self):
        password = uuid4().hex
        operator = get_user_model().objects.create_user("bench", password=password)
        operator.groups.add(Group.objects.get_or_create(name=role_names()["manage"])[0])
        gateway = Gateway.objects.create(
            tenant="control-test", facility_id=FACILITY, name="West"
        )
        config = json.loads(
            (
                Path(__file__).parents[1] / "profiles/sites/demo-west-activities.json"
            ).read_text()
        )
        config.update(facility_id=FACILITY, gateway_id=str(gateway.pk))
        with TemporaryDirectory() as tmp:
            manifest = Path(tmp) / "west.json"
            secret = Path(tmp) / "password"
            secret.write_text(password)
            manifest.write_text(json.dumps(config))
            args = [
                "bind",
                str(manifest),
                "--labconnect",
                self.live_server_url,
                "--operator",
                "bench",
                "--password-file",
                str(secret),
            ]
            with redirect_stdout(io.StringIO()):
                self.assertEqual(site_config(args), 0)
                self.assertEqual(site_config(args), 0)
        self.assertEqual(Device.objects.count(), 1)
        self.assertEqual(Audit.objects.get(action="device_bound").actor, operator)
        self.assertFalse(Session.objects.exists())


@override_settings(LABCONNECT_TENANT="control-test", LABCONNECT_FACILITY_ID=FACILITY)
class ConcurrentGatewayTests(TransactionTestCase):
    def test_slow_scan_allows_custody_and_revocation_with_rollback(self):
        token = uuid4().hex
        gateway = Gateway.objects.create(
            tenant="control-test",
            facility_id=FACILITY,
            name="West",
            token_digest=hashlib.sha256(token.encode()).hexdigest(),
        )
        device = Device.objects.create(
            gateway=gateway,
            name="Bench",
            profile="cbc-hl7-v1",
            mode="query",
            capabilities=["results", "query"],
            connection={},
        )
        operator = get_user_model().objects.create_user("manager")
        operator.groups.add(Group.objects.get_or_create(name=role_names()["manage"])[0])
        entered, release = Event(), Event()

        def slow_query(device, payload):
            services.audit(device.gateway, "test_inflight", device.pk)
            entered.set()
            if not release.wait(5):
                raise TimeoutError(
                    "A gateway request held an unrelated custody operation."
                )
            return b"", []

        def edge(action, payload):
            return APIClient().post(
                f"/api/labconnect/v1/edge/{action}/",
                payload,
                format="json",
                HTTP_AUTHORIZATION="Bearer " + token,
            )

        def scan():
            try:
                return edge(
                    "query",
                    {
                        "device_id": str(device.pk),
                        "wire_b64": base64.b64encode(b"query").decode(),
                    },
                )
            finally:
                connections.close_all()

        with (
            patch("standalone.services.query", slow_query),
            ThreadPoolExecutor(1) as pool,
        ):
            result = pool.submit(scan)
            try:
                self.assertTrue(entered.wait(5))
                raw = VECTORS["result"].encode()
                custody = edge(
                    "receipt",
                    {
                        "device_id": str(device.pk),
                        "edge_id": str(uuid4()),
                        "profile": device.profile,
                        "wire_b64": base64.b64encode(raw).decode(),
                        "captured_at": timezone.now().isoformat(),
                        "digest": hashlib.sha256(raw).hexdigest(),
                    },
                )
                self.assertEqual(custody.status_code, 200)
                signed_in = APIClient()
                signed_in.force_authenticate(operator)
                revoke = signed_in.post(
                    f"/api/labconnect/v1/facilities/{FACILITY}/gateways/{gateway.pk}/revoke/",
                    {},
                    format="json",
                )
                self.assertEqual(revoke.status_code, 200)
            finally:
                release.set()
            self.assertEqual(result.result(timeout=5).status_code, 403)
        self.assertEqual(Receipt.objects.count(), 1)
        self.assertFalse(Audit.objects.filter(action="test_inflight").exists())
