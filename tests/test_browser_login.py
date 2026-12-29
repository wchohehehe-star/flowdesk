"""Browser login, board access, and logout."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import threading
import time
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import app


def _free_port() -> int:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


class BrowserLoginTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._password = app.PASSWORD
        cls._host = app.HOST
        app.PASSWORD = "browser-owner-password"
        app.HOST = "127.0.0.1"
        app._LOGIN_FAILS.clear()
        app._GLOBAL_LOGIN_FAILS.clear()
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"
        cls.chrome_port = _free_port()
        cls.profile = Path("/tmp/flowdesk-chrome-profile")
        cls.profile.mkdir(exist_ok=True)
        cls.chrome = subprocess.Popen(
            [
                "google-chrome",
                "--headless=new",
                "--disable-gpu",
                "--no-sandbox",
                f"--remote-debugging-port={cls.chrome_port}",
                f"--user-data-dir={cls.profile}",
                "about:blank",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        cls.ws_url = cls._wait_ws()

    @classmethod
    def tearDownClass(cls):
        cls.chrome.kill()
        cls.server.shutdown()
        cls.server.server_close()
        app.PASSWORD = cls._password
        app.HOST = cls._host

    @classmethod
    def _wait_ws(cls) -> str:
        deadline = time.time() + 8
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{cls.chrome_port}/json/list", timeout=1) as response:
                    tabs = json.loads(response.read().decode())
                for tab in tabs:
                    if tab.get("webSocketDebuggerUrl"):
                        return tab["webSocketDebuggerUrl"]
            except Exception:
                time.sleep(0.1)
        raise RuntimeError("chrome debugging port did not start")

    def connect(self):
        import base64
        import os as os_module

        url = self.ws_url
        host_port, path = url.split("://", 1)[1].split("/", 1)
        host, port = host_port.split(":")
        sock = socket.create_connection((host, int(port)), timeout=8)
        key = base64.b64encode(os_module.urandom(16)).decode()
        request = (
            f"GET /{path} HTTP/1.1\r\n"
            f"Host: {host_port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        sock.sendall(request.encode())
        buffer = b""
        while b"\r\n\r\n" not in buffer:
            buffer += sock.recv(4096)
        self.sock = sock
        self.cdp_id = 0
        self.ws_buf = b""

    def cdp(self, method, params=None, timeout=8):
        import os as os_module

        if not getattr(self, "sock", None):
            self.connect()
        self.cdp_id += 1
        message_id = self.cdp_id
        payload = json.dumps({"id": message_id, "method": method, "params": params or {}}).encode()
        mask = os_module.urandom(4)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        if len(payload) < 126:
            header = bytes([0x81, 0x80 | len(payload)]) + mask
        else:
            header = bytes([0x81, 0x80 | 126]) + len(payload).to_bytes(2, "big") + mask
        self.sock.sendall(header + masked)
        self.sock.settimeout(timeout)
        deadline = time.time() + timeout
        while time.time() < deadline:
            message = self._read_frame()
            if message and message.get("id") == message_id:
                return message
        raise RuntimeError(f"no CDP response for {method}")

    def _read_frame(self):
        self.sock.settimeout(8)
        while True:
            data = self.ws_buf
            if len(data) >= 2:
                length = data[1] & 0x7F
                start = 2
                if length == 126 and len(data) >= 4:
                    length = int.from_bytes(data[2:4], "big")
                    start = 4
                elif length == 127 and len(data) >= 10:
                    length = int.from_bytes(data[2:10], "big")
                    start = 10
                header_ready = (data[1] & 0x7F) < 126 or start > 2
                if header_ready and len(data) >= start + length:
                    opcode = data[0] & 0x0F
                    payload = data[start : start + length]
                    self.ws_buf = data[start + length :]
                    if opcode != 1:
                        continue
                    return json.loads(payload.decode())
            chunk = self.sock.recv(65536)
            if not chunk:
                return None
            self.ws_buf += chunk

    def _old_cdp(self, method, params=None, timeout=8):
        import base64
        import hashlib
        import os as os_module

        url = self.ws_url
        host_port, path = url.split("://", 1)[1].split("/", 1)
        host, port = host_port.split(":")
        sock = socket.create_connection((host, int(port)), timeout=timeout)
        key = base64.b64encode(os_module.urandom(16)).decode()
        request = (
            f"GET /{path} HTTP/1.1\r\n"
            f"Host: {host_port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        sock.sendall(request.encode())
        buffer = b""
        while b"\r\n\r\n" not in buffer:
            buffer += sock.recv(4096)
        payload = json.dumps({"id": 1, "method": method, "params": params or {}}).encode()
        mask = os_module.urandom(4)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        if len(payload) < 126:
            header = bytes([0x81, 0x80 | len(payload)]) + mask
        else:
            header = bytes([0x81, 0x80 | 126]) + len(payload).to_bytes(2, "big") + mask
        sock.sendall(header + masked)
        sock.settimeout(timeout)
        data = b""
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                break
            data += chunk
            if len(data) < 2:
                continue
            length = data[1] & 0x7F
            start = 2
            if length == 126:
                if len(data) < 4:
                    continue
                length = int.from_bytes(data[2:4], "big")
                start = 4
            elif length == 127:
                if len(data) < 10:
                    continue
                length = int.from_bytes(data[2:10], "big")
                start = 10
            if len(data) >= start + length:
                message = json.loads(data[start : start + length].decode())
                data = data[start + length :]
                if message.get("id") == 1:
                    sock.close()
                    return message
        sock.close()
        raise RuntimeError("no CDP response")

    def wait_for_path(self, path: str, timeout: float = 5):
        deadline = time.time() + timeout
        seen = ""
        while time.time() < deadline:
            seen = self.evaluate("location.pathname") or ""
            if seen == path:
                return seen
            time.sleep(0.1)
        self.fail(f"expected {path}, last path was {seen}")

    def evaluate(self, expression: str):
        result = self.cdp("Runtime.evaluate", {"expression": expression, "awaitPromise": True, "returnByValue": True})
        return result.get("result", {}).get("result", {}).get("value")

    def test_browser_login_board_logout_and_wrong_password(self):
        self.cdp("Page.enable")
        self.cdp("Runtime.enable")
        self.cdp("Page.navigate", {"url": self.base + "/"})
        self.wait_for_path("/login")
        self.evaluate(
            "document.querySelector('#password').value = 'wrong-password';"
            "document.querySelector('form').submit();"
        )
        time.sleep(0.8)
        self.assertIn("error=1", self.evaluate("location.search"))
        self.evaluate(
            "document.querySelector('#password').value = 'browser-owner-password';"
            "document.querySelector('form').submit();"
        )
        time.sleep(1.0)
        self.assertEqual(self.evaluate("location.pathname"), "/")
        self.assertIn("資金流向", self.evaluate("document.body.innerText"))
        self.evaluate("document.querySelector('form.logout').submit();")
        self.wait_for_path("/login")
        self.cdp("Page.navigate", {"url": self.base + "/"})
        self.wait_for_path("/login")


if __name__ == "__main__":
    unittest.main()
