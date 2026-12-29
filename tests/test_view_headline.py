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


HOLD_CACHE_SCRIPT = r"""
const fs = require("fs");
const vm = require("vm");
const { createEnv } = require(process.argv[1]);
const appPath = process.argv[2];
const holdPath = process.argv[3];

function response(payload) {
  return Promise.resolve({ ok: true, json: async () => payload });
}

(async () => {
  let holdCalls = 0;
  const env = createEnv({
    appPath,
    scripts: [holdPath],
    fetchImpl(url) {
      const path = String(url);
      if (path.includes("/api/hold")) {
        holdCalls += 1;
        return response({
          generated_at: "2026-12-29 21:45:01",
          universe: { label: "美股", count: 1 },
          lists: { pass: [], near: [], risk: [], dilution: [] },
          test: {},
        });
      }
      if (path.includes("/api/flow")) {
        return response({
          headline: "收盤後候選名單：法人買超",
          quote_date: "2026-12-29",
          generated_at: "2026-12-29 16:00:00",
          market: { suitable_count: 1, listed_value: 1 },
          lists: {},
        });
      }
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
  await env.flush();
  env.context.show("hold");
  await env.flush();
  await env.flush();
  if (env.context.document.querySelector("#headline").textContent !== "中長期選股") {
    throw new Error("first hold visit headline: " + env.context.document.querySelector("#headline").textContent);
  }
  if (env.context.document.querySelector("#status").textContent !== "更新時間 2026-12-29 21:45:01") {
    throw new Error("first hold visit status: " + env.context.document.querySelector("#status").textContent);
  }
  env.context.show("screen");
  await env.flush();
  await env.flush();
  if (!String(env.context.document.querySelector("#headline").textContent).includes("法人")) {
    throw new Error("screen headline missing: " + env.context.document.querySelector("#headline").textContent);
  }
  const before = holdCalls;
  env.context.show("hold");
  if (env.context.document.querySelector("#headline").textContent !== "中長期選股") {
    throw new Error("cached hold headline: " + env.context.document.querySelector("#headline").textContent);
  }
  if (env.context.document.querySelector("#status").textContent !== "更新時間 2026-12-29 21:45:01") {
    throw new Error("cached hold status: " + env.context.document.querySelector("#status").textContent);
  }
  await env.flush();
  if (holdCalls !== before) throw new Error("cached hold visit fetched again");
  console.log("cached hold ok");
})().catch((error) => {
  console.error(error && error.stack || error);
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

    def test_second_hold_visit_restores_cached_headline_and_status(self):
        result = subprocess.run(
            [
                "node",
                "-e",
                HOLD_CACHE_SCRIPT,
                str(ROOT / "tests" / "home_refresh_harness.js"),
                str(ROOT / "static" / "app.js"),
                str(ROOT / "static" / "hold.js"),
            ],
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertIn("cached hold ok", result.stdout)
