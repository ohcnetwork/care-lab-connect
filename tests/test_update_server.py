"""Server release checks. Optional Docker test exercises a disposable production stack."""

import io
import json
import os
import secrets
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from deploy.updates import server


class ServerSafetyTest(unittest.TestCase):
    def test_private_env_values_and_permissions_survive_selector_changes(self):
        original = (
            b"# Private site\r\nSECRET='two\nlines'\r\nLABCONNECT_SERVER_IMAGE=old"
        )
        with tempfile.TemporaryDirectory() as raw:
            env = Path(raw) / "site.env"
            env.write_bytes(original)
            env.chmod(0o640)
            server._select(env, "care-labconnect-server:0.4.1")
            server._select(env, "care-labconnect-server:0.4.2")
            self.assertEqual(
                env.read_bytes(),
                original
                + b"\n"
                + server.MARKER
                + server.SELECTOR
                + b"care-labconnect-server:0.4.2\n",
            )
            self.assertEqual(env.stat().st_mode & 0o777, 0o640)
            with self.assertRaisesRegex(RuntimeError, "selector"):
                server._select(env, "bad\nSITE=changed")

    def test_wrong_or_extra_image_tags_fail_before_docker_load(self):
        tag = "care-labconnect-server:0.4.1"
        with tempfile.TemporaryDirectory() as raw:
            archive = Path(raw) / "release.tar.gz"
            for tags in (["other:0.4.1"], [tag, "unrelated:local"], [tag]):
                manifest = json.dumps(
                    [{"RepoTags": tags, "Config": "blobs/sha256/" + "0" * 64}]
                ).encode()
                with tarfile.open(archive, "w:gz") as tar:
                    file = tarfile.TarInfo("manifest.json")
                    file.size = len(manifest)
                    tar.addfile(file, io.BytesIO(manifest))
                if tags == [tag]:
                    server._check_archive(archive, tag)
                else:
                    with self.assertRaisesRegex(RuntimeError, "tag"):
                        server._check_archive(archive, tag)

    def test_existing_unrelated_tag_is_preserved(self):
        with (
            tempfile.TemporaryDirectory() as raw,
            patch.object(server, "Stack") as mocked,
            patch.object(server, "_check_archive", return_value="sha256:" + "1" * 64),
        ):
            stack = mocked.return_value
            stack.installed.return_value = (
                "0.4.0",
                server.Container("old-id", "old-ref", "running", "0", "now"),
            )
            stack.container.return_value = server.Container(
                "db-id", "db-ref", "running", "0", "now"
            )
            stack.docker.return_value = "sha256:" + "2" * 64
            with self.assertRaisesRegex(RuntimeError, "different local image"):
                server.apply(Path(raw) / "image", "0.4.1", {}, Path(raw))
            self.assertEqual(stack.docker.call_count, 1)
            self.assertEqual(stack.docker.call_args.args[:2], ("image", "ls"))
            stack.compose.assert_not_called()

    def test_recovery_refuses_a_different_project(self):
        with (
            tempfile.TemporaryDirectory() as raw,
            patch.object(server, "Stack") as mocked,
        ):
            state = Path(raw)
            journal = state / server.JOURNAL
            journal.write_text(
                json.dumps({"site": ["other-project", "/compose", "/env"]})
            )
            stack = mocked.return_value
            stack.project, stack.compose_file, stack.env_file = (
                "this-project",
                Path("/compose"),
                Path("/env"),
            )
            with self.assertRaisesRegex(RuntimeError, "different Compose installation"):
                server.recover({}, state)
            self.assertTrue(journal.exists())
            stack.compose.assert_not_called()

    def test_static_compose_or_different_service_image_fails_closed(self):
        stack = object.__new__(server.Stack)
        stack.project = "test"
        tag = "care-labconnect-server:0.4.1"
        model = {
            "name": "test",
            "services": dict.fromkeys(("web", "worker", "migrate"), {"image": tag}),
        }
        model["services"]["worker"] = {"image": "care-labconnect-server:0.4.0"}
        with (
            patch.object(stack, "model", return_value=model),
            self.assertRaisesRegex(RuntimeError, "installed Compose file"),
        ):
            stack.check_selector(tag, override=True)


@unittest.skipUnless(
    os.getenv("LABCONNECT_UPDATE_SMOKE_ARTIFACT"),
    "requires two release images and Docker Compose",
)
class ServerDockerTest(unittest.TestCase):
    def test_upgrade_migration_hold_failed_health_interruption_and_restart(self):
        root = Path(__file__).resolve().parents[1]
        source_version = os.environ["LABCONNECT_UPDATE_SMOKE_PREVIOUS"]
        target_version = os.environ["LABCONNECT_UPDATE_SMOKE_VERSION"]
        artifact = Path(os.environ["LABCONNECT_UPDATE_SMOKE_ARTIFACT"]).resolve()
        site = str(uuid4())
        with tempfile.TemporaryDirectory() as raw:
            state = Path(raw)
            env = state / "lab.env"
            password = secrets.token_hex(24)
            variables = {
                "LABCONNECT_SERVER_IMAGE": f"{server.REPOSITORY}:{source_version}",
                "LABCONNECT_DATABASE_URL": f"postgresql://labconnect:{password}@db:5432/labconnect",
                "LABCONNECT_POSTGRES_PASSWORD": password,
                "LABCONNECT_SECRET_KEY": secrets.token_hex(32),
                "LABCONNECT_TENANT": "updater-smoke",
                "LABCONNECT_FACILITY_ID": site,
                "LABCONNECT_ALLOWED_HOSTS": "lab.example.invalid",
                "LABCONNECT_PORT": "0",
                "CARE_API_URL": "https://care-api.example.invalid",
                "CARE_WEB_URL": "https://care.example.invalid",
                "CARE_SERVICE_USERNAME": "smoke",
                "CARE_SERVICE_PASSWORD": secrets.token_hex(16),
                "CARE_LOCATION_IDS": str(uuid4()),
            }
            env.write_text("".join(f"{k}={v}\n" for k, v in variables.items()))
            env.chmod(0o600)
            config = {
                "compose_file": str(root / "deploy/standalone/compose.yaml"),
                "env_file": str(env),
                "project_name": "lcupdate" + uuid4().hex[:12],
                "health_timeout": 12,
            }
            stack = server.Stack(config)
            # Keep cleanup inside TemporaryDirectory so the private environment still exists.
            try:
                stack.compose("up", "-d", "--no-build", "--pull", "never")
                self.assertEqual(server.installed_version(config), source_version)
                other_env = state / "different.env"
                other_env.write_bytes(env.read_bytes())
                with self.assertRaisesRegex(RuntimeError, "environment file"):
                    server.installed_version({**config, "env_file": str(other_env)})
                db = stack.compose("ps", "-q", "db")

                def sql(statement):
                    return stack.compose(
                        "exec",
                        "-T",
                        "db",
                        "psql",
                        "-XAtq",
                        "-v",
                        "ON_ERROR_STOP=1",
                        "-U",
                        "labconnect",
                        "-d",
                        "labconnect",
                        "-c",
                        statement,
                    )

                receipt_seed = """
import django, hashlib, uuid
django.setup()
from django.conf import settings
from django.utils import timezone
from standalone.models import Device, Gateway, Receipt
g = Gateway.objects.create(facility_id=settings.LABCONNECT_FACILITY_ID, tenant='updater-smoke', name='QA', revoked=True)
d = Device.objects.create(gateway=g, name='QA', profile='cbc-hl7-v1', mode='query', connection={})
wire = b'Synthetic retained receipt'
r = Receipt.objects.create(device=d, edge_id=uuid.uuid4(), wire=wire, digest=hashlib.sha256(wire).hexdigest(), captured_at=timezone.now(), status='review')
print(r.pk)
"""
                receipt = stack.compose(
                    "exec", "-T", "web", "python", "-c", receipt_seed
                )
                check_data = f"SELECT encode(wire, 'hex') FROM standalone_receipt WHERE id='{receipt}'"
                recorded = sql(check_data)
                self.assertEqual(recorded, b"Synthetic retained receipt".hex())

                # Make one applied migration appear pending in this disposable DB.
                sql(
                    "UPDATE django_migrations SET app='updater_smoke' WHERE app='sessions'"
                )
                with self.assertRaisesRegex(RuntimeError, "Migration preflight"):
                    server.apply(artifact, target_version, config, state)
                self.assertFalse((state / server.JOURNAL).exists())
                self.assertEqual(server.installed_version(config), source_version)
                self.assertEqual(
                    sql("SELECT count(*) FROM django_migrations WHERE app='sessions'"),
                    "0",
                )
                sql(
                    "UPDATE django_migrations SET app='sessions' WHERE app='updater_smoke'"
                )
                # A release that adds migrations is a planned upgrade: the operator runs
                # them with the reviewed image first (docs/updates.md). Do the same so the
                # patch, rollback and recovery paths below see no pending migration. The
                # hold check above already loaded the release image.
                stack.compose(
                    "run",
                    "--rm",
                    "--no-deps",
                    "--pull",
                    "never",
                    "-T",
                    "migrate",
                    "labconnect-server",
                    "migrate",
                    "--noinput",
                    selector=f"{server.REPOSITORY}:{target_version}",
                )

                # The real replacement runs, then a synthetic readiness failure forces rollback.
                bad_health = server.HEALTH_PROBE + (
                    "\nfrom importlib.metadata import version\n"
                    f"assert version('care-labconnect') != {target_version!r}"
                )
                with (
                    patch.object(server, "HEALTH_PROBE", bad_health),
                    self.assertRaisesRegex(RuntimeError, "Restored the previous"),
                ):
                    server.apply(artifact, target_version, config, state)
                self.assertEqual(server.installed_version(config), source_version)
                self.assertEqual(sql(check_data), recorded)

                # Death after durable selection and stop, before start. Recovery has no artifact.
                with (
                    patch.object(server.Stack, "start", side_effect=KeyboardInterrupt),
                    self.assertRaises(KeyboardInterrupt),
                ):
                    server.apply(artifact, target_version, config, state)
                self.assertTrue((state / server.JOURNAL).exists())
                server.recover(config, state)
                self.assertEqual(server.installed_version(config), source_version)
                self.assertFalse((state / server.JOURNAL).exists())

                server.apply(artifact, target_version, config, state)
                self.assertEqual(server.installed_version(config), target_version)
                self.assertFalse((state / server.JOURNAL).exists())
                stack.compose("up", "-d", "--no-build", "--pull", "never")
                self.assertEqual(server.installed_version(config), target_version)
                self.assertEqual(stack.compose("ps", "-q", "db"), db)
                self.assertEqual(sql(check_data), recorded)
            finally:
                stack.compose("down", "--volumes", "--remove-orphans")
