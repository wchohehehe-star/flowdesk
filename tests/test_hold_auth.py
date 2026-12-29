"""New hold routes require the same login as the rest of the site."""

from __future__ import annotations

import json
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import app


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class HoldAuthTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._password = app.PASSWORD
        cls._host = app.HOST
        app.PASSWORD = "owner-password"
        app.HOST = "127.0.0.1"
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

    def request(self, path):
        req = urllib.request.Request(self.base + path)
        opener = urllib.request.build_opener(NoRedirect)
        try:
            with opener.open(req, timeout=8) as response:
                return response.status, response.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read()

    def test_hold_routes_require_login(self):
        status, _body = self.request("/api/hold")
        self.assertEqual(status, 401)
        status, _body = self.request("/api/hold/lookup?ticker=PLTR")
        self.assertEqual(status, 401)
        status, body = self.request("/api/hold")
        self.assertEqual(json.loads(body)["error"], "請先登入")
