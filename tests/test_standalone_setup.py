import json
import uuid
from unittest.mock import patch
from urllib.parse import urlsplit

import requests
from django.contrib.auth import get_user_model
from django.test import Client, TestCase, override_settings

from standalone import site
from standalone.care_setup import PERMISSIONS, ROLE_NAME
from standalone.models import CareConnection, Gateway

API = "https://care-api.example.test"
FACILITY, OTHER = str(uuid.uuid4()), str(uuid.uuid4())
ROOT, ROLE, ACCOUNT, WARD = (str(uuid.uuid4()) for _ in range(4))


def old_key():
    from django.conf import settings

    return settings.SECRET_KEY


def reply(status, data=None):
    result = requests.Response()
    result.status_code = status
    result._content = json.dumps(data).encode() if data is not None else b""
    return result


class FakeCare:
    """Stock CARE routes used by setup, with one admin and the accounts setup creates."""

    def __init__(self):
        self.users = {"admin": "admin-pass"}
        self.tokens = {}
        self.calls = []
        self.role = None

    def __call__(self, method, url, headers=None, json=None, params=None, **_):
        path = urlsplit(url).path.removeprefix("/api/v1/")
        self.calls.append((method, path, json))
        who = self.tokens.get((headers or {}).get("Authorization", "")[7:])
        if path == "auth/login/":
            if self.users.get(json["username"]) != json["password"]:
                return reply(401, {"detail": "No active account"})
            token = uuid.uuid4().hex
            self.tokens[token] = json["username"]
            return reply(200, {"access": token, "refresh": "r"})
        if who is None:
            return reply(401, {"detail": "Not signed in"})
        admin = who == "admin"
        if path == "users/getcurrentuser/":
            return reply(
                200,
                {
                    "username": who,
                    "is_superuser": admin,
                    "is_service_account": not admin,
                },
            )
        if path == "facility/":
            return reply(
                200,
                {
                    "results": [
                        {"id": FACILITY, "name": "General Hospital"},
                        {"id": OTHER, "name": "Annex"},
                    ]
                },
            )
        if path in {f"facility/{FACILITY}/", f"facility/{OTHER}/"}:
            name = "General Hospital" if FACILITY in path else "Annex"
            return reply(
                200,
                {"id": path.split("/")[1], "name": name, "permissions": PERMISSIONS},
            )
        if path == "role/" and method == "GET":
            return reply(200, {"results": [self.role] if self.role else []})
        if path == "role/" and method == "POST":
            self.role = {
                "id": ROLE,
                "name": json["name"],
                "permissions": [{"slug": p} for p in json["permissions"]],
            }
            return reply(200, self.role)
        if path == "users/" and method == "POST":
            self.users[json["username"]] = json["password"]
            return reply(200, {"id": ACCOUNT, "username": json["username"]})
        if path.endswith("/organizations/"):
            return reply(200, {"results": [{"id": ROOT}]})
        if path.endswith(f"/organizations/{ROOT}/users/"):
            return reply(200, {"id": str(uuid.uuid4())})
        if path.endswith("/location/"):
            return reply(200, {"count": 1, "results": [{"id": WARD, "name": "Ward A"}]})
        if path == "password_change/":
            if self.users[who] != json["old_password"]:
                return reply(400, {"errors": [{"msg": "Wrong password"}]})
            self.users[who] = json["new_password"]
            return reply(200, {"message": "ok"})
        return reply(404, {"detail": path})


@override_settings(LABCONNECT_TENANT="setup-page", LABCONNECT_FACILITY_ID="")
class SetupPageTests(TestCase):
    def setUp(self):
        users = get_user_model().objects
        self.installer = users.create_user("field", password="field-pass-123")
        self.installer.is_staff = True
        self.installer.save()
        users.create_user("reader", password="reader-pass-123")
        self.care = FakeCare()
        self.enterContext(
            patch.object(requests.Session, "request", side_effect=self.care)
        )
        self.client = Client()

    def post(self, **data):
        return self.client.post("/setup", data)

    def sign_in_to_care(self):
        return self.post(
            action="care-sign-in",
            api_url=API,
            web_url="https://care.example.test",
            username="admin",
            password="admin-pass",
        )

    def test_first_load_sends_installers_to_setup_and_keeps_others_out(self):
        self.assertEqual(self.client.get("/")["Location"], "/login?next=%2Fsetup")
        self.assertTrue(
            self.client.login(username="reader", password="reader-pass-123")
        )
        self.assertEqual(self.client.get("/setup").status_code, 403)
        self.client.logout()
        signed = self.client.post(
            "/login",
            {"username": "field", "password": "field-pass-123", "next": "/setup"},
        )
        self.assertEqual(signed["Location"], "/setup")
        self.assertContains(self.client.get("/setup"), "Not set up")

    def test_admin_sign_in_creates_and_saves_the_service_account(self):
        self.client.force_login(self.installer)
        self.sign_in_to_care()
        page = self.client.get("/setup")
        self.assertContains(page, "General Hospital")
        self.assertNotContains(page, "admin-pass")
        self.post(action="choose-facility", facility=FACILITY)
        row = CareConnection.objects.get()
        self.assertEqual(
            (str(row.facility_id), row.facility_name, row.api_url),
            (FACILITY, "General Hospital", API),
        )
        self.assertTrue(row.username.startswith("labconnect-"))
        # Saved encrypted, never as the password itself.
        self.assertNotIn(site.password(), row.password)
        self.assertEqual(self.care.users[row.username], site.password())
        self.assertEqual(self.care.role["name"], ROLE_NAME)
        created = next(c for c in self.care.calls if c[1] == "users/")[2]
        self.assertTrue(created["is_service_account"])
        # The admin's credentials are used once and kept nowhere.
        self.assertNotIn("lc_setup_care", self.client.session)
        self.assertEqual(site.facility_id(), uuid.UUID(FACILITY))

        self.post(action="locations", locations=[WARD])
        self.assertEqual(site.current()["location_ids"], [WARD])
        self.assertEqual(self.client.get("/")["Location"], f"/facilities/{FACILITY}")

        old = site.password()
        self.post(action="rotate")
        self.assertNotEqual(site.password(), old)
        self.assertEqual(self.care.users[row.username], site.password())
        # A new server secret cannot read it, unless the old one is kept as a fallback.
        key = old_key()
        with self.settings(SECRET_KEY="another-secret"):
            self.assertRaises(site.SecretUnreadable, site.password)
        with self.settings(SECRET_KEY="another-secret", SECRET_KEY_FALLBACKS=[key]):
            self.assertEqual(self.care.users[row.username], site.password())

    def test_unknown_location_and_wrong_admin_are_refused(self):
        self.client.force_login(self.installer)
        page = self.client.post(
            "/setup",
            {
                "action": "care-sign-in",
                "api_url": API,
                "web_url": "https://care.example.test",
                "username": "admin",
                "password": "wrong",
            },
            follow=True,
        )
        self.assertContains(page, "did not accept that username")
        self.assertContains(
            self.client.post(
                "/setup",
                {
                    **dict(action="care-sign-in", username="admin", password="x"),
                    "api_url": "http://care.example.test",
                },
                follow=True,
            ),
            "Enter the CARE API address",
        )
        self.sign_in_to_care()
        self.post(action="choose-facility", facility=FACILITY)
        self.post(action="locations", locations=[str(uuid.uuid4())])
        self.assertEqual(site.current()["location_ids"], [])

    def test_moving_facility_needs_confirmation_and_revokes_gateways(self):
        self.client.force_login(self.installer)
        self.sign_in_to_care()
        self.post(action="choose-facility", facility=FACILITY)
        account = CareConnection.objects.get().username
        gateway = Gateway.objects.create(
            facility_id=FACILITY, tenant="setup-page", name="Lab PC"
        )
        self.sign_in_to_care()
        self.post(action="choose-facility", facility=OTHER)
        self.assertEqual(str(site.facility_id()), FACILITY)
        self.post(action="choose-facility", facility=OTHER, confirm="reset")
        row = CareConnection.objects.get()
        self.assertEqual((str(row.facility_id), row.username), (OTHER, account))
        gateway.refresh_from_db()
        self.assertTrue(gateway.revoked)

    def test_service_account_cannot_be_used_as_setup_admin(self):
        self.client.force_login(self.installer)
        self.care.users["svc"] = "svc-pass"
        self.care.tokens["t"] = "svc"
        page = self.client.post(
            "/setup",
            {
                "action": "care-sign-in",
                "api_url": API,
                "web_url": "https://care.example.test",
                "username": "svc",
                "password": "svc-pass",
            },
            follow=True,
        )
        self.assertContains(page, "not a service account")

    def test_unreachable_care_is_not_reported_as_a_wrong_password(self):
        self.client.force_login(self.installer)
        with patch.object(
            requests.Session, "request", side_effect=requests.ConnectionError
        ):
            page = self.client.post(
                "/setup",
                {
                    "action": "care-sign-in",
                    "api_url": API,
                    "web_url": "https://care.example.test",
                    "username": "admin",
                    "password": "admin-pass",
                },
                follow=True,
            )
        self.assertContains(page, "Could not reach CARE")
