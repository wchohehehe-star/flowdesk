"""Auth, throttling, headers, traversal, and API token checks."""

from __future__ import annotations

import json
import os
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import app


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class SecurityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._password = app.PASSWORD
        cls._host = app.HOST
        cls._token = os.environ.get("FLOWDESK_API_TOKEN")
        app.PASSWORD = "owner-password"
        app.HOST = "127.0.0.1"
        os.environ["FLOWDESK_API_TOKEN"] = "reader-token-value"
        app._LOGIN_FAILS.clear()
        app._API_FAILS.clear()
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        app.PASSWORD = cls._password
        app.HOST = cls._host
        if cls._token is None:
            os.environ.pop("FLOWDESK_API_TOKEN", None)
        else:
            os.environ["FLOWDESK_API_TOKEN"] = cls._token

    def request(self, path, method="GET", data=None, headers=None):
        req = urllib.request.Request(self.base + path, data=data, headers=headers or {}, method=method)
        opener = urllib.request.build_opener(NoRedirect)
        try:
            with opener.open(req, timeout=8) as response:
                return response.status, response.headers, response.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.headers, exc.read()

    def test_security_headers_and_health_are_public(self):
        status, headers, body = self.request("/healthz")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {"ok": True})
        self.assertEqual(headers.get("X-Content-Type-Options"), "nosniff")
        self.assertEqual(headers.get("Referrer-Policy"), "same-origin")
        self.assertIn("frame-ancestors 'none'", headers.get("Content-Security-Policy"))
        self.assertEqual(headers.get("Cache-Control"), "no-store")

    def test_protected_page_and_head_require_login(self):
        status, _headers, _body = self.request("/")
        self.assertEqual(status, 303)
        status, _headers, _body = self.request("/api/tw/sectors")
        self.assertEqual(status, 401)
        status, _headers, _body = self.request("/", method="HEAD")
        self.assertEqual(status, 303)

    def test_login_sets_secure_flags_only_when_public_and_accepts_password(self):
        body = urllib.parse.urlencode({"password": "owner-password", "next": "/"}).encode()
        status, headers, _body = self.request(
            "/login",
            method="POST",
            data=body,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        self.assertEqual(status, 303)
        cookie = headers.get("Set-Cookie") or ""
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Lax", cookie)
        self.assertNotIn("owner-password", cookie)
        token = cookie.split(";", 1)[0].split("=", 1)[1]
        status, _headers, page = self.request("/", headers={"Cookie": f"flowdesk_auth={token}"})
        self.assertEqual(status, 200)
        self.assertIn("資金流向".encode(), page)

    def test_wrong_length_password_does_not_crash(self):
        app._LOGIN_FAILS.clear()
        body = urllib.parse.urlencode({"password": "no", "next": "/"}).encode()
        status, _headers, _body = self.request(
            "/login",
            method="POST",
            data=body,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        self.assertEqual(status, 303)

    def test_login_throttle_ignores_spoofed_forwarded_for_on_local_bind(self):
        app._LOGIN_FAILS.clear()
        app._GLOBAL_LOGIN_FAILS.clear()
        body = urllib.parse.urlencode({"password": "wrong-password", "next": "/"}).encode()
        for index in range(app.LOGIN_LIMIT + 1):
            status, _headers, _body = self.request(
                "/login",
                method="POST",
                data=body,
                headers={
                    "Content-Type": "application/x-www-form-urlencoded",
                    "X-Forwarded-For": f"203.0.113.{index}",
                },
            )
            self.assertEqual(status, 303)
        self.assertEqual(len(app._LOGIN_FAILS), 1)
        good = urllib.parse.urlencode({"password": "owner-password", "next": "/"}).encode()
        status, headers, _body = self.request(
            "/login",
            method="POST",
            data=good,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        self.assertEqual(status, 303)
        self.assertIn("flowdesk_auth=", headers.get("Set-Cookie") or "")

    def test_null_origin_allowed_only_for_same_origin_fetch(self):
        app._LOGIN_FAILS.clear()
        body = urllib.parse.urlencode({"password": "owner-password", "next": "/"}).encode()
        status, _headers, _body = self.request(
            "/login",
            method="POST",
            data=body,
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Origin": "null",
            },
        )
        self.assertEqual(status, 403)
        status, headers, _body = self.request(
            "/login",
            method="POST",
            data=body,
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Origin": "null",
                "Sec-Fetch-Site": "same-origin",
            },
        )
        self.assertEqual(status, 303)
        self.assertIn("flowdesk_auth=", headers.get("Set-Cookie") or "")
        status, headers, _body = self.request("/login")
        self.assertEqual(headers.get("Referrer-Policy"), "same-origin")

    def test_public_host_without_password_fails_closed(self):
        app.PASSWORD = ""
        app.HOST = "0.0.0.0"
        try:
            status, _headers, body = self.request("/")
            self.assertEqual(status, 503)
            self.assertIn("登入尚未設定".encode(), body)
            status, _headers, body = self.request("/healthz")
            self.assertEqual(status, 200)
        finally:
            app.PASSWORD = "owner-password"
            app.HOST = "127.0.0.1"

    def test_path_traversal_is_rejected(self):
        cookie = self._login_cookie()
        status, body = self.raw_get("/../app.py", cookie)
        self.assertEqual(status, 404)
        self.assertNotIn(b"FLOWDESK_PASSWORD", body)
        status, body = self.raw_get("/static/../app.py", cookie)
        self.assertEqual(status, 404)
        self.assertNotIn(b"def main", body)

    def raw_get(self, path, cookie):
        import http.client
        host, port = self.base.split("://", 1)[1].split(":")
        conn = http.client.HTTPConnection(host, int(port), timeout=8)
        conn.putrequest("GET", path, skip_host=True)
        conn.putheader("Host", f"{host}:{port}")
        conn.putheader("Cookie", cookie)
        conn.endheaders()
        response = conn.getresponse()
        body = response.read()
        conn.close()
        return response.status, body

    def _login_cookie(self):
        app._LOGIN_FAILS.clear()
        body = urllib.parse.urlencode({"password": "owner-password", "next": "/"}).encode()
        _status, headers, _body = self.request(
            "/login",
            method="POST",
            data=body,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        cookie = headers.get("Set-Cookie") or ""
        return cookie.split(";", 1)[0]

    def test_api_token_failures_are_throttled_and_query_token_rejected(self):
        app._API_FAILS.clear()
        status, _headers, _body = self.request("/api/data?token=reader-token-value")
        self.assertEqual(status, 400)
        last = 0
        for _ in range(app.API_FAIL_LIMIT + 1):
            last, headers, _body = self.request("/api/data", headers={"Authorization": "Bearer wrong"})
            self.assertEqual(headers.get("Cache-Control"), "no-store")
        self.assertEqual(last, 429)

    def test_symbol_limit(self):
        symbols = ",".join(f"A{i}" for i in range(30))
        status, _headers, body = self.request(
            "/api/data?symbols=" + symbols,
            headers={"Authorization": "Bearer reader-token-value"},
        )
        self.assertEqual(status, 400)
        self.assertIn(b"24", body)

    def test_chart_escape_is_present(self):
        source = (Path(__file__).resolve().parents[1] / "static" / "app.js").read_text(encoding="utf-8")
        self.assertIn("function escapeHtml", source)
        self.assertIn("escapeHtml(data.broker)", source)
        self.assertNotIn("${data.broker} ${bucket", source)


if __name__ == "__main__":
    unittest.main()
