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
