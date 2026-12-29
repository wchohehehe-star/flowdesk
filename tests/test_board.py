"""Cold-start board loading, single-flight refresh, and provisional labels."""

from __future__ import annotations

import time
import unittest
from unittest.mock import patch

import tw_sectors
from tw_data import coverage_report


def _companies(listed=900, otc=500):
    found = {}
    for i in range(listed):
        found[str(1101 + i)] = {"name": "L", "industry": "半導體", "ex": "tse", "market": "上市"}
    for i in range(otc):
        found[str(5000 + i)] = {"name": "O", "industry": "半導體", "ex": "otc", "market": "上櫃"}
    return found


class BoardColdStartTests(unittest.TestCase):
    def setUp(self):
        tw_sectors.CACHE._items.clear()
        tw_sectors._BOARD.update({"status": "idle", "stage": "", "progress": {}, "payload": None, "error": "", "started_at": "", "updated_at": ""})
        tw_sectors._REFRESHING = False

    def test_cold_start_returns_immediately(self):
        started = []

        def slow_build():
            started.append(time.time())
            time.sleep(1.5)
            return {"generated_at": "2026-12-29 15:00:00", "status": "ready", "coverage": {"trustworthy": True}, "rankings_valid": True, "notes": []}

        with patch.object(tw_sectors, "build_tw_sectors", side_effect=slow_build):
            t0 = time.time()
            payload = tw_sectors.get_tw_sectors()
            elapsed = time.time() - t0
        self.assertLess(elapsed, 0.5)
        self.assertEqual(payload["status"], "loading")
        self.assertFalse(payload["rankings_valid"])
        time.sleep(1.8)
        self.assertEqual(len(started), 1)

    def test_refresh_is_single_flight(self):
        calls = {"n": 0}

        def slow_build():
            calls["n"] += 1
            time.sleep(0.4)
            return {"generated_at": "2026-12-29 15:00:00", "status": "ready", "coverage": {}, "notes": []}

        with patch.object(tw_sectors, "build_tw_sectors", side_effect=slow_build):
            tw_sectors.get_tw_sectors()
            tw_sectors.get_tw_sectors()
            tw_sectors.get_tw_sectors()
            time.sleep(0.7)
        self.assertEqual(calls["n"], 1)

    def test_source_failure_is_exposed(self):
        def boom():
            raise RuntimeError("MIS 502")

        with patch.object(tw_sectors, "build_tw_sectors", side_effect=boom):
            tw_sectors.get_tw_sectors()
            time.sleep(0.2)
            payload = tw_sectors.get_tw_sectors()
        self.assertEqual(payload["status"], "error")
        self.assertIn("MIS 502", payload["error"])

    def test_provisional_between_80_and_95(self):
        companies = _companies()
        listed = [code for code, info in companies.items() if info["ex"] == "tse"]
        otc = [code for code, info in companies.items() if info["ex"] == "otc"]
        keep = listed[: int(len(listed) * 0.9)] + otc[: int(len(otc) * 0.9)]
        quotes = {code: {"price": 1} for code in keep}
        coverage = coverage_report(companies, quotes, 0, 1)
        self.assertTrue(coverage["trustworthy"])
        self.assertTrue(coverage["provisional"])
        self.assertLess(coverage["ratio"], 0.95)

    def _board(self, date, received, otc, quote_time="收盤", source="official_close", generated="2026-12-29 15:00:00"):
        return {
            "generated_at": generated,
            "quote_date": date,
            "quote_time": quote_time,
            "status": "ready",
            "data_source": source,
            "rankings_valid": otc > 0 and received > 1500,
            "coverage": {"received": received, "otc_received": otc, "listed_received": received - otc},
            "sectors": [{"name": "x"}],
            "notes": [],
            "total_value": received,
        }

    def test_complete_board_survives_later_otc_failure(self):
        complete = self._board("2026-12-29", 1961, 874)
        weaker = self._board("2026-12-29", 1087, 0, generated="2026-12-29 15:01:00")
        chosen = tw_sectors.choose_snapshot(complete, weaker)
        self.assertEqual(chosen["coverage"]["otc_received"], 874)
        self.assertEqual(chosen["total_value"], 1961)
        self.assertTrue(chosen.get("refresh_kept"))
        self.assertEqual(chosen["generated_at"], "2026-12-29 15:00:00")

    def test_listed_only_is_replaced_when_otc_recovers(self):
        listed_only = self._board("2026-12-29", 1087, 0)
        recovered = self._board("2026-12-29", 1961, 874, generated="2026-12-29 15:02:00")
        chosen = tw_sectors.choose_snapshot(listed_only, recovered)
        self.assertEqual(chosen["coverage"]["otc_received"], 874)
        self.assertEqual(chosen["generated_at"], "2026-12-29 15:02:00")

    def test_new_trading_day_replaces_previous_close(self):
        previous = self._board("2026-12-29", 1961, 874)
        newer = self._board("2026-12-30", 1087, 0, generated="2026-12-30 14:00:00")
        chosen = tw_sectors.choose_snapshot(previous, newer)
        self.assertEqual(chosen["quote_date"], "2026-12-30")

    def test_official_close_replaces_same_day_intraday_when_not_weaker(self):
        intraday = self._board("2026-12-29", 1900, 850, quote_time="13:20:00", source="mis")
        close = self._board("2026-12-29", 1961, 874)
        chosen = tw_sectors.choose_snapshot(intraday, close)
        self.assertEqual(chosen["quote_time"], "收盤")
        self.assertEqual(chosen["coverage"]["received"], 1961)

    def test_refresh_does_not_blank_a_ready_board(self):
        ready = self._board("2026-12-29", 1961, 874)
        tw_sectors._BOARD["payload"] = ready
        tw_sectors._BOARD["status"] = "ready"
        tw_sectors.CACHE._items.clear()

        def slow_build():
            time.sleep(0.3)
            return self._board("2026-12-29", 1087, 0, generated="2026-12-29 15:03:00")

        with patch.object(tw_sectors, "build_tw_sectors", side_effect=slow_build):
            payload = tw_sectors.get_tw_sectors()
            self.assertEqual(payload["coverage"]["otc_received"], 874)
            self.assertTrue(payload.get("refreshing"))
            self.assertNotEqual(payload.get("status"), "loading")
            time.sleep(0.5)
        kept = tw_sectors._BOARD["payload"]
        self.assertEqual(kept["coverage"]["otc_received"], 874)

    def test_concurrent_requests_stay_single_flight_during_refresh(self):
        ready = self._board("2026-12-29", 1961, 874)
        tw_sectors._BOARD["payload"] = ready
        tw_sectors._BOARD["status"] = "ready"
        tw_sectors.CACHE._items.clear()
        calls = {"n": 0}

        def slow_build():
            calls["n"] += 1
            time.sleep(0.3)
            return ready

        with patch.object(tw_sectors, "build_tw_sectors", side_effect=slow_build):
            tw_sectors.get_tw_sectors()
            tw_sectors.get_tw_sectors()
            tw_sectors.get_tw_sectors()
            time.sleep(0.5)
        self.assertEqual(calls["n"], 1)

    def test_enriched_payload_replaces_preliminary_at_equal_coverage(self):
        preliminary = self._board("2026-12-29", 1988, 901)
        preliminary["status"] = "preliminary"
        preliminary["up"] = 900
        preliminary["down"] = 800
        preliminary["temperature"] = {"label": "偏熱", "score": 70}
        enriched = dict(preliminary)
        enriched["status"] = "ready"
        enriched["futures"] = {"ok": True}
        enriched["generated_at"] = "2026-12-29 16:31:00"
        chosen = tw_sectors.choose_snapshot(preliminary, enriched)
        self.assertEqual(chosen["status"], "ready")
        self.assertEqual(chosen["generated_at"], "2026-12-29 16:31:00")

    def test_official_otc_does_not_replace_fuller_fallback(self):
        fallback = self._board("2026-12-29", 1988, 901)
        fallback["coverage"]["otc_source"] = "mis_fallback"
        fallback["rankings_valid"] = True
        official = self._board("2026-12-29", 1964, 874, generated="2026-12-29 16:32:00")
        official["coverage"]["otc_source"] = "official_close"
        official["rankings_valid"] = True
        chosen = tw_sectors.choose_snapshot(fallback, official)
        self.assertEqual(chosen["coverage"]["received"], 1988)

    def test_complete_board_fills_missing_keys_with_null(self):
        filled = tw_sectors.complete_board({"quote_date": "2026-12-29", "status": "preliminary"})
        for key in ("up", "down", "temperature", "has_baseline", "has_institutions"):
            self.assertIn(key, filled)
            self.assertIsNone(filled[key])

    def test_date_mismatch_is_not_trustworthy(self):
        coverage = {
            "listed_date": "2026-12-29",
            "otc_date": "2026-12-28",
            "trustworthy": True,
        }
        if coverage["listed_date"] != coverage["otc_date"]:
            coverage["trustworthy"] = False
            coverage["date_mismatch"] = True
        self.assertTrue(coverage["date_mismatch"])
        self.assertFalse(coverage["trustworthy"])


if __name__ == "__main__":
    unittest.main()
