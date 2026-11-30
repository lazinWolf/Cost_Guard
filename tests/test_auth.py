"""Optional login (costguard.auth): off by default, enforced on every route but the probes when on."""

import base64
import json
import os
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import main
from costguard import auth

COMPARISON = json.loads((Path(__file__).resolve().parent.parent / "examples" / "comparison.json").read_text())
ON = {"COSTGUARD_AUTH_PASSWORD": "s3cret-pass", "COSTGUARD_AUTH_USER": "admin"}


def basic(user: str, password: str) -> dict:
    return {"Authorization": "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()}


class AuthOffTests(unittest.TestCase):
    def test_everything_open_without_a_password(self):
        with patch.dict(os.environ, {"COSTGUARD_AUTH_PASSWORD": ""}):
            client = TestClient(main.app)
            self.assertEqual(client.post("/compare", json=COMPARISON).status_code, 200)
            self.assertEqual(client.get("/login", follow_redirects=False).status_code, 303)


class AuthOnTests(unittest.TestCase):
    def setUp(self):
        auth._failures.clear()
        self.env = patch.dict(os.environ, ON)
        self.env.start()
        self.addCleanup(self.env.stop)
        self.client = TestClient(main.app)

    def test_probes_stay_open(self):
        self.assertEqual(self.client.get("/health").status_code, 200)
        self.assertNotEqual(self.client.get("/api/v1/ready").status_code, 401)

    def test_api_requires_credentials(self):
        response = self.client.post("/compare", json=COMPARISON)
        self.assertEqual(response.status_code, 401)
        self.assertIn("Basic", response.headers["www-authenticate"])
        self.assertEqual(self.client.post("/compare", json=COMPARISON,
                                          headers=basic("admin", "wrong")).status_code, 401)
        self.assertEqual(self.client.post("/compare", json=COMPARISON,
                                          headers=basic("admin", "s3cret-pass")).status_code, 200)

    def test_pages_redirect_to_login_and_session_works(self):
        page = self.client.get("/reports?x=1", headers={"accept": "text/html"}, follow_redirects=False)
        self.assertEqual(page.status_code, 303)
        self.assertEqual(page.headers["location"], "/login?next=/reports%3Fx%3D1")
        bad = self.client.post("/login", data={"username": "admin", "password": "nope", "next": "/"})
        self.assertEqual(bad.status_code, 401)
        good = self.client.post("/login", data={"username": "admin", "password": "s3cret-pass", "next": "/reports"},
                                follow_redirects=False)
        self.assertEqual(good.status_code, 303)
        self.assertEqual(good.headers["location"], "/reports")
        cookie = good.headers["set-cookie"]
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=lax", cookie)
        self.assertEqual(self.client.post("/compare", json=COMPARISON).status_code, 200)

    def test_login_cannot_redirect_off_site(self):
        for target in ("https://evil.example", "//evil.example", "/\\evil.example"):
            response = self.client.post("/login", data={"username": "admin", "password": "s3cret-pass",
                                                        "next": target}, follow_redirects=False)
            self.assertEqual(response.headers["location"], "/")

    def test_tampered_or_stale_session_rejected(self):
        self.client.cookies.set(auth.SESSION_COOKIE, "admin:99999999999:" + "0" * 64)
        self.assertEqual(self.client.post("/compare", json=COMPARISON).status_code, 401)
        valid = auth.session_cookie("admin")
        with patch.dict(os.environ, {"COSTGUARD_AUTH_PASSWORD": "rotated"}):
            self.client.cookies.set(auth.SESSION_COOKIE, valid)
            self.assertEqual(self.client.post("/compare", json=COMPARISON).status_code, 401)

    def test_failed_sign_ins_are_throttled(self):
        for _ in range(auth.MAX_FAILURES):
            self.client.post("/login", data={"username": "admin", "password": "nope"})
        locked = self.client.post("/login", data={"username": "admin", "password": "s3cret-pass"})
        self.assertEqual(locked.status_code, 429)
        self.assertEqual(self.client.post("/compare", json=COMPARISON,
                                          headers=basic("admin", "s3cret-pass")).status_code, 429)

    def test_spoofed_forwarded_for_does_not_dodge_throttle(self):
        request = type("R", (), {"headers": {"x-forwarded-for": "1.2.3.4, 203.0.113.9, 130.211.0.1"},
                                 "client": None})()
        self.assertEqual(auth.client_address(request), "203.0.113.9")

    def test_security_headers(self):
        response = self.client.get("/health", headers={"x-forwarded-proto": "https"})
        self.assertEqual(response.headers["x-content-type-options"], "nosniff")
        self.assertEqual(response.headers["x-frame-options"], "DENY")
        self.assertIn("max-age", response.headers["strict-transport-security"])
        self.assertNotIn("strict-transport-security", self.client.get("/health").headers)


class PublicUrlTests(unittest.TestCase):
    def test_gateway_settings_link_is_never_a_guessed_localhost(self):
        from costguard.api import gateway_status
        with patch.dict(os.environ, {"BIFROST_PUBLIC_URL": "", "GATEWAY_URL": "http://127.0.0.1:9"}):
            self.assertIsNone(gateway_status()["settings_url"])
        with patch.dict(os.environ, {"BIFROST_PUBLIC_URL": "http://localhost:8080", "GATEWAY_URL": "http://127.0.0.1:9"}):
            self.assertEqual(gateway_status()["settings_url"], "http://localhost:8080")


if __name__ == "__main__":
    unittest.main()
