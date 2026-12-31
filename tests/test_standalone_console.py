"""Browser-form authentication, session-bound API dispatch, scope and replay behavior."""

from datetime import timedelta
from unittest.mock import patch
from uuid import UUID, uuid4

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import Client, RequestFactory, TestCase, override_settings
from django.utils import timezone

from standalone.console import ConsoleError, FacilityAPI
from standalone.models import ActivityBinding, Audit, Device, Gateway
from standalone.operators import role_names

FACILITY = UUID("88fdab81-fe40-4b6a-b75d-f22d4302a838")


@override_settings(
    LABCONNECT_TENANT="console-test",
    LABCONNECT_FACILITY_ID=str(FACILITY),
    LABCONNECT_FACILITY_NAME="District laboratory",
)
class ConsoleFormTests(TestCase):
    base = f"/facilities/{FACILITY}"
    setup_url = base + "?tab=settings"

    def setUp(self):
        self.client = Client(enforce_csrf_checks=True)
        self.password = uuid4().hex
        self.user = get_user_model().objects.create_user(
            "console-user", password=self.password
        )
        self.grant("manage")

    def grant(self, *roles):
        self.user.groups.set(
            [Group.objects.get_or_create(name=role_names()[role])[0] for role in roles]
        )

    def token(self):
        return self.client.cookies[settings.CSRF_COOKIE_NAME].value

    def login(self, target=None):
        self.client.get("/login")
        return self.client.post(
            "/login",
            {
                "username": self.user.get_username(),
                "password": self.password,
                "csrfmiddlewaretoken": self.token(),
                "next": target or self.base,
            },
        )

    def post(self, path, body, **extra):
        return self.client.post(
            path, {**body, "csrfmiddlewaretoken": self.token()}, **extra
        )

    def test_session_csrf_login_deep_link_and_logout(self):
        deep = self.base + "?tab=worklist"
        challenge = self.client.get(deep)
        self.assertEqual(challenge.status_code, 302)
        form = self.client.get(challenge["Location"])
        self.assertContains(form, 'method="post"')
        self.assertEqual(form.context["next"], deep)
        old = self.token()
        credentials = {
            "username": self.user.get_username(),
            "password": self.password,
            "next": deep,
        }
        no_token = self.client.post("/login", credentials)
        self.assertContains(no_token, "submit the form again", status_code=403)
        success = self.post("/login", credentials)
        self.assertEqual((success.status_code, success["Location"]), (303, deep))
        self.assertNotEqual(old, self.token())
        work = self.client.get(deep, HTTP_ACCEPT="text/html")
        self.assertContains(work, "District laboratory")
        self.assertIn("no-store", work["Cache-Control"])
        self.assertEqual(self.client.get("/logout").status_code, 405)
        self.assertEqual(
            self.client.post("/logout", {"csrfmiddlewaretoken": old}).status_code, 403
        )
        logged_out = self.post("/logout", {})
        self.assertEqual(
            (logged_out.status_code, logged_out["Location"]), (303, "/login")
        )
        self.assertEqual(self.client.get(deep).status_code, 302)

    def test_forbidden_next_and_wrong_tenant_do_not_grant_access(self):
        result = self.login("https://external.invalid/login?token=ignored")
        self.assertEqual(result["Location"], self.base)
        self.assertEqual(
            self.client.get(f"/facilities/{uuid4()}?tab=worklist").status_code, 403
        )
        with override_settings(LABCONNECT_TENANT="second-tenant"):
            self.assertEqual(self.client.get(self.base).status_code, 403)
        self.grant("read")
        self.assertEqual(
            self.client.get(self.base + "?tab=clinical-review").status_code, 403
        )
        self.assertNotContains(self.client.get(self.base), "Clinical review")
        self.assertEqual(
            self.post(
                self.setup_url, {"action": "enroll", "name": "Denied"}
            ).status_code,
            403,
        )
        self.assertFalse(Gateway.objects.exists())
        self.grant()
        self.assertEqual(self.client.get(self.base).status_code, 403)

    def test_native_facility_form_calls_real_endpoint_and_preserves_failures(self):
        self.login()
        payload = {"action": "enroll", "name": "West <script>unsafe</script>"}
        self.assertEqual(self.client.post(self.setup_url, payload).status_code, 403)
        self.assertEqual(
            self.post(self.setup_url, payload, HTTP_ORIGIN="null").status_code, 403
        )
        self.assertEqual(
            self.post(self.setup_url, {**payload, "name": ""}).status_code, 400
        )
        self.assertFalse(Gateway.objects.exists())
        issued = self.post(self.setup_url, payload, HTTP_ORIGIN="http://testserver")
        self.assertEqual(issued.status_code, 200)
        self.assertIn("no-store", issued["Cache-Control"])
        code = issued.context["issued"]["credential"]
        self.assertContains(issued, code)
        gateway = Gateway.objects.get(facility_id=FACILITY, tenant="console-test")
        self.assertEqual(
            Audit.objects.get(action="enrollment_created").actor, self.user
        )
        reread = self.client.get(self.setup_url)
        self.assertNotContains(reread, code)
        self.assertNotContains(reread, "<script>unsafe</script>")
        self.assertContains(reread, "West &lt;script&gt;unsafe&lt;/script&gt;")
        confirmation = self.post(
            self.setup_url, {"action": "revoke", "gateway": str(gateway.pk)}
        )
        self.assertEqual(confirmation.status_code, 200)
        self.assertFalse(Gateway.objects.get().revoked)
        revoked = self.post(
            self.setup_url, {"action": "confirm-revoke", "gateway": str(gateway.pk)}
        )
        self.assertEqual(revoked.status_code, 303)
        self.assertTrue(Gateway.objects.get().revoked)
        self.assertContains(
            self.client.get(revoked["Location"]), "Lab PC disconnected."
        )
        self.assertNotContains(
            self.client.get(revoked["Location"]), "Lab PC disconnected."
        )

    def test_adding_an_analyzer_starts_with_its_model_and_keeps_a_refused_form(self):
        self.login()
        gateway = Gateway.objects.create(
            tenant="console-test", facility_id=FACILITY, name="Lab PC"
        )
        add = self.setup_url + "&add=1&step=2"
        models = self.client.get(add)
        self.assertContains(models, "Choose the analyzer model")
        self.assertNotContains(models, "OHC Reference")
        self.assertNotContains(models, "Add analyzer")
        self.assertContains(
            self.client.get(add + "&profile=erba-h560-v1"), "go live yet"
        )
        form = add + "&profile=adx-heme-340-v1"
        self.assertContains(self.client.get(form), 'value="0.0.0.0:2575"')
        sent = {
            "action": "bind",
            "profile": "adx-heme-340-v1",
            "gateway": str(gateway.pk),
            "name": "Hematology 1",
            "mode": "results",
            "listen": "0.0.0.0:2575",
            "peer_ip": "192.168.0.1033",
        }
        refused = self.post(form, sent)
        self.assertContains(refused, "four numbers with dots", status_code=400)
        self.assertContains(refused, 'value="Hematology 1"', status_code=400)
        added = self.post(
            form,
            {**sent, "peer_ip": " 192.168.0.103 ", "program": ' "C:\\Lab\\Heme.exe" '},
        )
        self.assertEqual(added.status_code, 303)
        connection = Device.objects.get().connection
        self.assertEqual(connection["peer_ip"], "192.168.0.103")
        self.assertEqual(connection["program"], "C:\\Lab\\Heme.exe")
        self.assertContains(self.client.get(form), 'value="0.0.0.0:2576"')

    def test_setup_steps_follow_the_analyzer(self):
        self.login()
        flow = self.base + "?tab=settings"
        self.assertContains(self.client.get(flow), "No analyzers yet")
        self.assertEqual(self.client.get(flow + "&add=1&step=5").context["step"], 1)
        gateway = Gateway.objects.create(
            tenant="console-test", facility_id=FACILITY, name="Lab PC"
        )
        self.assertEqual(self.client.get(flow + "&add=1").context["step"], 2)
        device = Device.objects.create(
            gateway=gateway,
            activity_revision=0,
            name="Heme",
            profile="adx-heme-340-v1",
            mode="results",
            capabilities=["results"],
            connection={"transport": "mllp", "listen": "127.0.0.1:2575"},
        )
        machine = flow + f"&machine={device.pk}"
        self.assertContains(self.client.get(flow), "Check test names and units<span")
        self.assertEqual(self.client.get(machine).context["step"], 3)
        ActivityBinding.objects.create(
            device=device,
            activity_id=uuid4(),
            slug="cbc",
            title="CBC",
            fingerprint="f" * 64,
            assays={
                "wbc": {"source_code": "WBC", "unit": "10*9/L", "specimen": "EDTA"}
            },
            revision=1,
            approved_by=self.user,
        )
        waiting = self.client.get(machine)
        self.assertEqual(waiting.context["step"], 4)
        self.assertContains(waiting, 'http-equiv="refresh"')
        device.commissioning = {
            "connection_ok": True,
            "specimen_type": "EDTA",
            "analytes": [{"code": "WBC", "unit": "10*9/L"}],
        }
        device.save(update_fields=["commissioning"])
        self.assertEqual(self.client.get(machine).context["step"], 5)
        old = self.client.get(self.base + f"?tab=machine-setup&machine={device.pk}")
        self.assertEqual(
            old["Location"],
            self.base + f"?tab=settings&machine={device.pk}&step=3",
        )
        for tab, moved in {
            "facility-setup&connect=1": "settings&connect=1",
            "mapping-approvals": "settings&matches=1",
        }.items():
            old = self.client.get(self.base + "?tab=" + tab)
            self.assertEqual(old["Location"], self.base + "?tab=" + moved)

    def test_a_failed_page_is_logged_without_the_error_text(self):
        self.login()
        self.client.raise_request_exception = False
        with (
            patch(
                "standalone.console_overview.page_context",
                side_effect=RuntimeError("Patient Asha"),
            ),
            self.assertLogs("standalone.apps", "ERROR") as logged,
        ):
            page = self.client.get(f"/facilities/{FACILITY}")
        self.assertContains(page, "Something went wrong", status_code=500)
        self.assertIn("RuntimeError at", logged.output[0])
        self.assertNotIn("Asha", logged.output[0])

    def test_overview_names_connection_faults_and_links_to_the_fix(self):
        self.login()
        gateway = Gateway.objects.create(
            tenant="console-test",
            facility_id=FACILITY,
            name="Lab PC",
            last_seen=timezone.now(),
        )
        device = Device.objects.create(
            gateway=gateway,
            activity_revision=0,
            name="Heme",
            profile="adx-heme-340-v1",
            mode="results",
            capabilities=["results"],
            status="bench_verified",
            connection={
                "transport": "mllp",
                "listen": "0.0.0.0:2575",
                "peer_ip": "192.0.2.1",
            },
        )
        fix = f"?tab=settings&amp;machine={device.pk}&amp;step=2"
        blocked = {"last_error": "port_in_use"}
        refused = {"refused_peer": "192.0.2.9"}
        for telemetry, shown, hidden in (
            (blocked, "Port blocked", "Address does not match"),
            # The last error outlives its fault; a listening port is not blocked.
            ({**blocked, "listening": True}, "Results are not going", "Port blocked"),
            (refused, "A device at 192.0.2.9 tried", "Port blocked"),
            ({**refused, "connected": True}, "Heme", "Address does not match"),
        ):
            Device.objects.filter(pk=device.pk).update(telemetry=telemetry)
            page = self.client.get(self.base)
            self.assertContains(page, shown)
            self.assertNotContains(page, hidden)
        Device.objects.filter(pk=device.pk).update(telemetry=blocked)
        self.assertContains(self.client.get(self.base), fix)
        # A new address clears the fault the lab PC reported about the old one.
        self.post(
            self.setup_url,
            {
                "action": "edit-connection",
                "machine": device.pk,
                "listen": "0.0.0.0:2580",
                "peer_ip": "192.0.2.1",
            },
        )
        page = self.client.get(self.base)
        self.assertNotContains(page, "Port blocked")
        self.assertNotContains(page, "Paused with results waiting")
        Device.objects.filter(pk=device.pk).update(
            telemetry={"queue_depth": 2}, paused=True
        )
        self.assertContains(
            self.client.get(self.base), "Paused with results waiting", count=1
        )
        Gateway.objects.filter(pk=gateway.pk).update(
            last_seen=timezone.now() - timedelta(hours=1)
        )
        page = self.client.get(self.base)
        self.assertContains(page, "Lab PC not responding")
        self.assertNotContains(page, "Port blocked")
        with patch("standalone.console_overview.worker_running", return_value=True):
            page = self.client.get(self.base)
        self.assertNotContains(page, "Results are not going to CARE")

    def test_closed_company_program_is_named_only_while_it_matters(self):
        self.login()
        gateway = Gateway.objects.create(
            tenant="console-test",
            facility_id=FACILITY,
            name="Lab PC",
            last_seen=timezone.now(),
        )
        device = Device.objects.create(
            gateway=gateway,
            activity_revision=0,
            name="Chem",
            profile="adx-autochem-200-v1",
            mode="results",
            capabilities=["results"],
            status="bench_verified",
            connection={
                "transport": "mllp",
                "listen": "127.0.0.1:2575",
                "peer_ip": "127.0.0.1",
                "program": "C:\\AutoChem\\AutoChem.exe",
            },
        )
        row = Device.objects.filter(pk=device.pk)
        setup = f"{self.setup_url}&machine={device.pk}&step=2"

        def closed():
            return self.client.get("/health/status/").json()["closed_programs"]

        for state, overview, connection, tray in (
            ("running", None, "Open</small>", []),
            ("closed", "Open AutoChem.exe on", "Closed. Open it", ["Chem"]),
            ("missing", "no C:\\AutoChem\\AutoChem.exe", "Not found on", ["Chem"]),
            (None, None, "Not checked yet", []),
        ):
            with self.subTest(state=state):
                row.update(telemetry={"program": state} if state else {})
                page = self.client.get(self.base)
                if overview:
                    self.assertContains(page, overview, count=1)
                else:
                    self.assertNotContains(page, "AutoChem.exe")
                self.assertContains(self.client.get(setup), connection)
                self.assertEqual(closed(), tray)
        row.update(telemetry={"program": "closed"})
        for hold in ({"paused": True}, {"paused": False, "status": "draft"}):
            row.update(**hold)
            self.assertNotContains(self.client.get(self.base), "program is closed")
            self.assertEqual(closed(), [])
        row.update(status="bench_verified")
        Gateway.objects.filter(pk=gateway.pk).update(
            last_seen=timezone.now() - timedelta(hours=1)
        )
        self.assertEqual(closed(), [], "an old report from a lab PC that is off")
        Gateway.objects.filter(pk=gateway.pk).update(last_seen=timezone.now())
        edit = {
            "action": "edit-connection",
            "machine": device.pk,
            "listen": "127.0.0.1:2575",
            "peer_ip": "127.0.0.1",
            "program": "",
        }
        self.post(self.setup_url, edit)
        # The lab PC's last report on the old path may land after the setting is cleared.
        row.update(telemetry={"program": "closed"})
        page = self.client.get(self.base)
        self.assertContains(page, "Connection saved.")
        self.assertNotContains(page, "Results sent before that did not arrive")
        self.assertNotContains(page, "program is closed")
        self.assertEqual(closed(), [])
        self.post(self.setup_url, {**edit, "listen": "127.0.0.1:2576"})
        self.assertContains(
            self.client.get(self.base), "Results sent before that did not arrive"
        )

    def test_internal_dispatch_still_requires_origin_session_csrf_and_scope(self):
        self.login()
        factory = RequestFactory()
        posted = factory.post(self.setup_url, {})
        posted.user = self.user
        posted.session = self.client.session
        dispatch = FacilityAPI(posted, FACILITY, "settings")
        with self.assertRaises(ConsoleError) as denied:
            dispatch("lc-enroll", method="POST", data={"name": "Missing CSRF"})
        self.assertEqual(denied.exception.status, 403)
        with self.assertRaises(ConsoleError) as foreign:
            dispatch("lc-dashboard", facility_id=uuid4())
        self.assertEqual(foreign.exception.status, 403)
        view_request = self.client.get(self.base).wsgi_request
        with self.assertRaises(ConsoleError) as wrong_method:
            FacilityAPI(view_request, FACILITY, "settings")(
                "lc-enroll", method="POST", data={"name": "GET"}
            )
        self.assertEqual(wrong_method.exception.status, 405)
        self.assertFalse(Gateway.objects.exists())

    def test_auto_refresh_and_public_assets_are_limited(self):
        self.login()
        self.assertContains(self.client.get(self.base), 'http-equiv="refresh"')
        self.assertNotContains(
            self.client.get(self.base + "?issue=deleted"), 'http-equiv="refresh"'
        )
        self.assertNotContains(self.client.get(self.setup_url), 'http-equiv="refresh"')
        self.assertEqual(
            self.client.get("/static/standalone/console.css")["Content-Type"],
            "text/css; charset=utf-8",
        )
        self.assertEqual(
            self.client.get("/static/standalone/unlisted.txt").status_code, 404
        )
        self.assertEqual(
            self.client.get("/THIRD_PARTY_NOTICES.txt").content,
            self.client.get("/static/standalone/THIRD_PARTY_NOTICES.txt").content,
        )
