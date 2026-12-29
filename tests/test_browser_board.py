"""Rendered Taiwan board text must not show undefined, NaN, or null."""

from __future__ import annotations

import threading
import time
import unittest
from http.server import ThreadingHTTPServer

import app
from tests.test_browser_login import BrowserLoginTests, _free_port


STATES = {
    "preliminary": {
        "status": "preliminary",
        "quote_date": "2026-12-29",
        "quote_time": "收盤",
        "generated_at": "2026-12-29 16:30:07",
        "rankings_valid": True,
        "has_baseline": True,
        "base_date": "2026-12-28",
        "has_institutions": True,
        "up": 900,
        "down": 800,
        "temperature": {"label": "偏熱", "score": 70, "advice": "測試"},
        "coverage": {"received": 1988, "requested": 1999, "ratio": 0.9945, "listed_received": 1087, "listed_requested": 1096, "otc_received": 901, "otc_requested": 903},
        "total_value": 630741450354,
        "sectors": [],
        "themes": [],
        "notes": ["上櫃先用 MIS 最後行情。這不是櫃買官方收盤統計。"],
        "history_days": 1,
        "history_dates": ["2026-12-28"],
    },
    "ready": {
        "status": "ready",
        "quote_date": "2026-12-29",
        "quote_time": "收盤",
        "generated_at": "2026-12-29 16:31:00",
        "rankings_valid": True,
        "has_baseline": True,
        "base_date": "2026-12-28",
        "has_institutions": True,
        "up": 910,
        "down": 790,
        "temperature": {"label": "偏熱", "score": 72, "advice": "測試"},
        "coverage": {"received": 1988, "requested": 1999, "ratio": 0.9945},
        "total_value": 630741450354,
        "sectors": [],
        "themes": [],
        "notes": ["目前顯示 2026-12-29 上市官方收盤，上櫃是 MIS 最後行情，不是櫃買官方收盤。"],
        "history_days": 1,
        "history_dates": ["2026-12-28"],
    },
    "otc_fallback": {
        "status": "ready",
        "quote_date": "2026-12-29",
        "quote_time": "收盤",
        "generated_at": "2026-12-29 16:31:00",
        "rankings_valid": True,
        "has_baseline": True,
        "base_date": "2026-12-28",
        "up": None,
        "down": None,
        "temperature": None,
        "coverage": {"received": 1988, "requested": 1999, "ratio": 0.9945, "otc_source": "mis_fallback"},
        "sectors": [],
        "themes": [],
        "notes": ["上櫃先用 MIS 最後行情。這不是櫃買官方收盤統計。"],
        "history_days": 1,
        "history_dates": ["2026-12-28"],
    },
    "error": {
        "status": "error",
        "error": "來源沒有回應",
        "quote_date": "",
        "generated_at": "2026-12-29 16:32:00",
        "rankings_valid": False,
        "coverage": {},
        "sectors": [],
        "themes": [],
        "notes": ["讀取失敗：來源沒有回應"],
    },
}


class BrowserBoardTextTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._password = app.PASSWORD
        app.PASSWORD = ""
        app.HOST = "127.0.0.1"
        self_host = app.HOST
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"
        cls.helper = BrowserLoginTests()
        cls.helper.chrome_port = _free_port()
        cls.helper.profile = __import__("pathlib").Path("/tmp/flowdesk-board-chrome")
        cls.helper.profile.mkdir(exist_ok=True)
        import subprocess
        cls.helper.chrome = subprocess.Popen(
            ["google-chrome", "--headless=new", "--disable-gpu", "--no-sandbox",
             f"--remote-debugging-port={cls.helper.chrome_port}",
             f"--user-data-dir={cls.helper.profile}", "about:blank"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        BrowserLoginTests.chrome_port = cls.helper.chrome_port
        cls.helper.ws_url = BrowserLoginTests._wait_ws()

    @classmethod
    def tearDownClass(cls):
        cls.helper.chrome.kill()
        cls.server.shutdown()
        cls.server.server_close()
        app.PASSWORD = cls._password

    def test_rendered_states_do_not_print_undefined_nan_or_null(self):
        self.helper.cdp("Page.enable")
        self.helper.cdp("Runtime.enable")
        self.helper.cdp("Page.navigate", {"url": self.base + "/"})
        time.sleep(0.8)
        self.helper.evaluate(
            "new Promise((resolve) => {"
            "  const started = Date.now();"
            "  const tick = () => {"
            "    if (!state.loading.tw && !state.loading.home) return resolve(true);"
            "    if (Date.now() - started > 15000) return resolve(false);"
            "    setTimeout(tick, 100);"
            "  };"
            "  tick();"
            "})"
        )
        for name, payload in STATES.items():
            text = self.helper.evaluate(
                "clearBoardPoll();"
                "state.loading.tw = false;"
                "state.stale.tw = false;"
                "state.stale.home = false;"
                "state.data.tw = " + __import__("json").dumps(payload, ensure_ascii=False) + ";"
                "state.data.home = state.data.tw;"
                "show('tw');"
                "renderTw();"
                "document.querySelector('#view-tw').innerText + ' ' + document.querySelector('#headline').innerText;"
            )
            self.assertIsInstance(text, str, name)
            lowered = text.lower()
            self.assertNotIn("undefined", lowered, name)
            self.assertNotIn("nan", lowered, name)
            self.assertNotRegex(text, r"\bnull\b", name)
            if name == "preliminary":
                self.assertIn("還在計算", text)
                self.assertNotIn("行情覆蓋不足", text)


if __name__ == "__main__":
    unittest.main()
