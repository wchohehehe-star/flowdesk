"""Read-only data endpoint authentication."""

from __future__ import annotations

import json
import os
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import app


class DataApiAuthTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._old_token = os.environ.get("FLOWDESK_API_TOKEN")
        cls._old_password = app.PASSWORD
        app.PASSWORD = "ui-password"
        app.AUTH_TOKEN = "unused"
        os.environ["FLOWDESK_API_TOKEN"] = "test-reader-token"
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        if cls._old_token is None:
            os.environ.pop("FLOWDESK_API_TOKEN", None)
        else:
            os.environ["FLOWDESK_API_TOKEN"] = cls._old_token
        app.PASSWORD = cls._old_password

    def setUp(self):
        import app as app_module
        app_module._API_FAILS.clear()

    def _request(self, path, headers=None, method="GET"):
        request = urllib.request.Request(self.base + path, headers=headers or {}, method=method)
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8")
            try:
                payload = json.loads(body)
            except json.JSONDecodeError:
                payload = {"raw": body}
            return exc.code, payload

    def test_disabled_when_token_unset(self):
        os.environ.pop("FLOWDESK_API_TOKEN", None)
        try:
            status, payload = self._request("/api/data", {"Authorization": "Bearer anything"})
            self.assertEqual(status, 503)
            self.assertIn("disabled", payload["error"])
        finally:
            os.environ["FLOWDESK_API_TOKEN"] = "test-reader-token"

    def test_rejects_missing_and_wrong_token(self):
        status, _payload = self._request("/api/data")
        self.assertEqual(status, 401)
        status, _payload = self._request("/api/data", {"Authorization": "Bearer wrong-token"})
        self.assertEqual(status, 401)

    def test_rejects_token_in_query_string(self):
        status, payload = self._request("/api/data?token=test-reader-token")
        self.assertEqual(status, 400)
        self.assertIn("Authorization", payload["error"])

    def test_password_cookie_does_not_open_data_endpoint(self):
        status, _payload = self._request("/api/data", {"Cookie": "flowdesk_auth=unused"})
        self.assertEqual(status, 401)

    def test_post_is_rejected(self):
        status, payload = self._request(
            "/api/data",
            {"Authorization": "Bearer test-reader-token"},
            method="POST",
        )
        self.assertEqual(status, 405)
        self.assertEqual(payload["error"], "GET only")

    def test_manifest_is_public_json(self):
        request = urllib.request.Request(self.base + "/manifest.webmanifest")
        with urllib.request.urlopen(request, timeout=10) as response:
            self.assertEqual(response.status, 200)
            self.assertIn("manifest", response.headers.get("Content-Type", ""))
            payload = json.loads(response.read().decode("utf-8"))
        self.assertEqual(payload["short_name"], "flowdesk")

    def test_login_page_still_required_for_ui(self):
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, headers, newurl):
                return None

        opener = urllib.request.build_opener(NoRedirect)
        request = urllib.request.Request(self.base + "/")
        try:
            opener.open(request, timeout=10)
            self.fail("UI should still require the password login")
        except urllib.error.HTTPError as exc:
            self.assertEqual(exc.code, 303)
            self.assertIn("/login", exc.headers.get("Location", ""))


if __name__ == "__main__":
    unittest.main()
