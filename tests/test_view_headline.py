"""Late responses and other tabs must not rewrite the shared headline."""

from __future__ import annotations

import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


SCRIPT = r"""
const { createEnv } = require(process.argv[1]);
const appPath = process.argv[2];

function response(payload) {
  return Promise.resolve({ ok: true, json: async () => payload });
}

(async () => {
  let release;
  const screenWait = new Promise((resolve) => { release = resolve; });
  const env = createEnv({
    appPath,
    fetchImpl(url) {
      if (String(url).includes("/api/flow")) return screenWait.then(() => response({
        headline: "收盤後候選名單：法人買超",
        quote_date: "2026-12-29",
        generated_at: "2026-12-29 16:00:00",
        market: { suitable_count: 1, listed_value: 1 },
        lists: {},
      }));
      return response({
        status: "ready",
        quote_date: "2026-12-29",
        quote_time: "收盤",
        generated_at: "2026-12-29 15:00:00",
        rankings_valid: true,
        sectors: [],
        notes: [],
      });
    },
  });
  env.context.__state.view = "screen";
  const pending = env.context.load("screen");
  env.context.__state.view = "hold";
  env.context.document.querySelector("#headline").textContent = "中長期選股";
  env.context.document.querySelector("#status").textContent = "更新時間 hold";
  release();
  await pending;
  await env.flush();
  const headline = env.context.document.querySelector("#headline").textContent;
  const status = env.context.document.querySelector("#status").textContent;
  if (headline !== "中長期選股") {
    console.error("headline changed to", headline);
    process.exit(1);
  }
  if (status !== "更新時間 hold") {
    console.error("status changed to", status);
    process.exit(1);
  }
  env.context.__state.data.screen = {
    headline: "收盤後候選名單：法人買超",
    quote_date: "2026-12-29",
    generated_at: "2026-12-29 16:00:00",
    market: { suitable_count: 1, listed_value: 1 },
  };
  env.context.renderScreen();
  if (env.context.document.querySelector("#headline").textContent !== "中長期選股") {
    console.error("renderScreen overwrote headline");
    process.exit(1);
  }
  console.log("ok");
})().catch((error) => {
  console.error(error);
  process.exit(1);
});
"""


class ViewHeadlineTests(unittest.TestCase):
    def test_late_screen_response_does_not_overwrite_hold_headline(self):
        result = subprocess.run(
            ["node", "-e", SCRIPT, str(ROOT / "tests" / "home_refresh_harness.js"), str(ROOT / "static" / "app.js")],
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertIn("ok", result.stdout)
