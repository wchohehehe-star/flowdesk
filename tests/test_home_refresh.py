"""Home page must refresh a saved snapshot and keep retrying."""

from __future__ import annotations

import json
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

function board(generated, extra) {
  return Object.assign({
    status: "ready",
    quote_date: "2026-12-29",
    quote_time: "收盤",
    generated_at: generated,
    rankings_valid: true,
    sectors: [],
    notes: [],
  }, extra || {});
}

function response(payload, ok) {
  return Promise.resolve({
    ok: ok !== false,
    json: async () => payload,
  });
}

(async () => {
  if (scenario === "returning") {
    const old = board("2026-12-29 18:22:00", { rankings_valid: false });
    const env = createEnv({
      appPath,
      storage: { flowdesk_last_snapshot_v1: JSON.stringify({ tw: old }) },
      fetchImpl: () => response(board("2026-12-29 20:40:00")),
    });
    await env.flush();
    if (!env.fetches.length) throw new Error("returning visitor did not fetch");
    if (env.context.__state.data.home.generated_at !== "2026-12-29 20:40:00") {
      throw new Error("old snapshot was not replaced");
    }
    console.log("returning ok");
    return;
  }
  if (scenario === "no-date") {
    const old = board("2026-12-29 18:22:00");
    let calls = 0;
    const env = createEnv({
      appPath,
      storage: { flowdesk_last_snapshot_v1: JSON.stringify({ tw: old }) },
      fetchImpl: () => {
        calls += 1;
        if (calls === 1) return response({ status: "loading", generated_at: "2026-12-29 20:41:00" });
        return response(board("2026-12-29 20:42:00"));
      },
    });
    await env.flush();
    if (!env.pendingTimers().length) throw new Error("missing quote_date did not schedule a retry");
    await env.runTimers();
    if (calls < 2) throw new Error("retry did not fetch again");
    if (env.context.__state.data.home.generated_at !== "2026-12-29 20:42:00") {
      throw new Error("retry did not replace the snapshot");
    }
    console.log("no-date ok");
    return;
  }
  if (scenario === "error-recover") {
    let calls = 0;
    const env = createEnv({
      appPath,
      storage: { flowdesk_last_snapshot_v1: JSON.stringify({ tw: board("2026-12-29 18:22:00") }) },
      fetchImpl: () => {
        calls += 1;
        if (calls === 1) return Promise.reject(new Error("暫時失敗"));
        return response(board("2026-12-29 20:43:00"));
      },
    });
    await env.flush();
    if (!/上次資料|更新中|讀取中/.test(env.status())) throw new Error("error status did not say previous data is updating: " + env.status());
    if (!env.pendingTimers().length) throw new Error("failed fetch did not retry");
    await env.runTimers();
    if (env.context.__state.data.home.generated_at !== "2026-12-29 20:43:00") throw new Error("recovery did not replace data");
    console.log("error-recover ok");
    return;
  }
  if (scenario === "no-duplicate") {
    const env = createEnv({
      appPath,
      storage: { flowdesk_last_snapshot_v1: JSON.stringify({ tw: board("2026-12-29 18:22:00") }) },
      fetchImpl: () => response(board("2026-12-29 20:44:00", { status: "preliminary", refreshing: true })),
    });
    await env.flush();
    env.context.show("tw");
    env.context.show("home");
    env.context.show("tw");
    await env.flush();
    const pending = env.pendingTimers().length;
    if (pending > 1) throw new Error("tab switching stacked timers: " + pending);
    console.log("no-duplicate ok", pending);
    return;
  }
  if (scenario === "home-to-tw" || scenario === "tw-to-home" || scenario === "home-to-brokers") {
    let release;
    const gate = new Promise((resolve) => { release = resolve; });
    let boardCalls = 0;
    const env = createEnv({
      appPath,
      storage: { flowdesk_last_snapshot_v1: JSON.stringify({ tw: board("2026-12-29 18:22:00") }) },
      fetchImpl: (url) => {
        if (String(url).includes("/brokers/")) {
          return response({ generated_at: "2026-12-29 20:46:00", pairs: [], status: "ready" });
        }
        boardCalls += 1;
        if (scenario === "tw-to-home" && boardCalls === 1) {
          return response(board("2026-12-29 20:46:00", { live: true }));
        }
        return gate.then(() => response(board("2026-12-29 20:47:00", { live: true })));
      },
    });
    await env.flush();
    if (scenario === "tw-to-home") {
      env.context.show("tw");
      env.context.load("tw");
      await env.flush();
      if (!env.refreshDisabled()) throw new Error("tw load did not disable refresh");
      env.context.show("home");
    } else {
      if (!env.refreshDisabled()) throw new Error("home load did not disable refresh");
      env.context.show(scenario === "home-to-tw" ? "tw" : "brokers");
    }
    await env.flush();
    if (scenario === "home-to-brokers" && env.refreshDisabled()) {
      throw new Error("brokers kept refresh disabled while only the board was loading");
    }
    if (scenario !== "home-to-brokers" && !env.refreshDisabled()) {
      throw new Error("visible board view enabled refresh while its load was in flight");
    }
    release();
    await env.flush();
    if (env.refreshDisabled()) throw new Error(scenario + " left refresh disabled");
    if (env.context.__state.view !== "brokers" && env.liveHidden()) {
      throw new Error(scenario + " did not refresh the live badge");
    }
    console.log(scenario + " ok");
    return;
  }
  if (scenario === "final-stops") {
    const env = createEnv({
      appPath,
      fetchImpl: () => response(board("2026-12-29 20:45:00")),
    });
    await env.flush();
    if (env.pendingTimers().length) throw new Error("final data kept polling");
    console.log("final-stops ok");
    return;
  }
  throw new Error("unknown scenario");
})().catch((error) => {
  console.error(error && error.stack || error);
  process.exit(1);
});
"""


class HomeRefreshTests(unittest.TestCase):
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

    def test_returning_visitor_fetches_and_replaces_saved_snapshot(self):
        self.assertIn("returning ok", self.run_scenario("returning"))

    def test_response_without_quote_date_retries(self):
        self.assertIn("no-date ok", self.run_scenario("no-date"))

    def test_error_then_recovery(self):
        self.assertIn("error-recover ok", self.run_scenario("error-recover"))

    def test_tab_switching_does_not_stack_timers(self):
        self.assertIn("no-duplicate ok", self.run_scenario("no-duplicate"))

    def test_final_data_stops_polling(self):
        self.assertIn("final-stops ok", self.run_scenario("final-stops"))

    def test_home_to_tw_mid_load_reenables_refresh(self):
        self.assertIn("home-to-tw ok", self.run_scenario("home-to-tw"))

    def test_tw_to_home_mid_load_reenables_refresh(self):
        self.assertIn("tw-to-home ok", self.run_scenario("tw-to-home"))

    def test_home_to_brokers_mid_load_reenables_refresh(self):
        self.assertIn("home-to-brokers ok", self.run_scenario("home-to-brokers"))


if __name__ == "__main__":
    unittest.main()
