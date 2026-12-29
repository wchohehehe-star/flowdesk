"""Watchlist status must wait for in-flight loads and fail only after a real error."""

from __future__ import annotations

import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "static" / "app.js"
HARNESS = Path(__file__).resolve().parent / "home_refresh_harness.js"

SCRIPT = r"""
const { createEnv } = require(process.argv[1]);
const appPath = process.argv[2];
const scenario = process.argv[3];

function board(generated) {
  return {
    status: "ready",
    quote_date: "2026-12-29",
    quote_time: "收盤",
    generated_at: generated,
    rankings_valid: true,
    sectors: [],
    notes: [],
  };
}

function us(generated) {
  return { generated_at: generated, last_day: "2026-12-29", live: false, sectors: [], fine: [], notes: [] };
}

function response(payload) {
  return Promise.resolve({ ok: true, json: async () => payload });
}

(async () => {
  if (scenario === "reopen-while-loading") {
    let releaseUs;
    const usWait = new Promise((resolve) => { releaseUs = resolve; });
    const env = createEnv({
      appPath,
      storage: { flowdesk_last_snapshot_v1: JSON.stringify({ tw: board("2026-12-29 18:00:00"), us: us("2026-12-29 18:00:00") }) },
      fetchImpl(url) {
        const path = String(url);
        if (path.includes("/api/us/")) return usWait.then(() => response(us("2026-12-29 21:00:00")));
        if (path.includes("/api/tw/")) return response(board("2026-12-29 21:00:00"));
        return response({});
      },
    });
    await env.flush();
    env.context.show("watch");
    await env.flush();
    env.context.show("home");
    env.context.show("watch");
    await env.flush();
    if (env.status().includes("更新失敗")) throw new Error("reopen during load reported failure: " + env.status());
    releaseUs();
    await env.flush();
    await env.flush();
    if (env.status() !== "自選股已更新。") throw new Error("finished load status: " + env.status());
    console.log("reopen-while-loading ok");
    return;
  }
  if (scenario === "real-failure") {
    const env = createEnv({
      appPath,
      storage: { flowdesk_last_snapshot_v1: JSON.stringify({ tw: board("2026-12-29 18:00:00"), us: us("2026-12-29 18:00:00") }) },
      fetchImpl(url) {
        const path = String(url);
        if (path.includes("/api/us/")) return Promise.reject(new Error("us down"));
        if (path.includes("/api/tw/")) return response(board("2026-12-29 21:00:00"));
        return response({});
      },
    });
    await env.flush();
    env.context.show("watch");
    await env.flush();
    await env.flush();
    if (env.status() !== "更新失敗，仍顯示上次自選資料。") throw new Error("real failure status: " + env.status());
    env.context.show("home");
    env.context.show("watch");
    await env.flush();
    await env.flush();
    if (env.status() !== "更新失敗，仍顯示上次自選資料。") throw new Error("reopened failure status: " + env.status());
    console.log("real-failure ok");
    return;
  }
  throw new Error("unknown scenario");
})().catch((error) => {
  console.error(error && error.stack || error);
  process.exit(1);
});
"""


class WatchStatusTests(unittest.TestCase):
    def run_scenario(self, name: str) -> str:
        result = subprocess.run(
            ["node", "-e", SCRIPT, str(HARNESS), str(APP), name],
            cwd=ROOT,
            text=True,
            capture_output=True,
            timeout=20,
        )
        if result.returncode != 0:
            self.fail(result.stderr or result.stdout or f"{name} failed")
        return result.stdout

    def test_reopening_watch_while_us_load_runs_is_not_a_failure(self):
        self.assertIn("reopen-while-loading ok", self.run_scenario("reopen-while-loading"))

    def test_watch_reports_failure_only_after_a_real_failed_response(self):
        self.assertIn("real-failure ok", self.run_scenario("real-failure"))


if __name__ == "__main__":
    unittest.main()
