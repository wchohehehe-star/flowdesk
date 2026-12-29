"""Universe completeness, OTC fallback, and stale snapshot disclosure."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import tw_data
import tw_sectors
from tw_data import (
    LISTED_MIN_UNIVERSE,
    OTC_MIN_UNIVERSE,
    close_coverage,
    coverage_report,
    load_companies,
)


def _market(listed: int, otc: int) -> dict[str, dict]:
    found = {}
    for i in range(listed):
        code = f"{1000 + i}"
        if code[0] == "0":
            continue
        found[code] = {"name": code, "industry": "半導體", "ex": "tse", "market": "上市"}
    # 1000+ may include codes starting with 1 only if >=1000. Use 1101+ style via offset.
    found = {}
    for i in range(listed):
        code = str(1101 + i)
        found[code] = {"name": code, "industry": "半導體", "ex": "tse", "market": "上市"}
    for i in range(otc):
        code = str(5000 + i)
        found[code] = {"name": code, "industry": "半導體", "ex": "otc", "market": "上櫃"}
    return found


def _quotes_for(companies: dict[str, dict]) -> dict[str, dict]:
    return {
        code: {"price": 10, "prev": 10, "open": 10, "high": 10, "low": 10, "value": 1_000_000}
        for code in companies
    }


class UniverseCoverageTests(unittest.TestCase):
    def test_empty_otc_universe_is_not_full_coverage(self):
        companies = _market(LISTED_MIN_UNIVERSE, 0)
        coverage = coverage_report(companies, _quotes_for(companies), 0, 1)
        self.assertTrue(coverage["otc_missing"])
        self.assertEqual(coverage["otc_requested"], 0)
        self.assertEqual(coverage["otc_ratio"], 0.0)
        self.assertFalse(coverage["trustworthy"])

    def test_empty_listed_universe_is_not_full_coverage(self):
        companies = _market(0, OTC_MIN_UNIVERSE)
        coverage = coverage_report(companies, _quotes_for(companies), 0, 1)
        self.assertTrue(coverage["listed_missing"])
        self.assertEqual(coverage["listed_ratio"], 0.0)
        self.assertFalse(coverage["trustworthy"])

    def test_truncated_otc_list_is_not_full_coverage(self):
        companies = _market(LISTED_MIN_UNIVERSE, 50)
        coverage = coverage_report(companies, _quotes_for(companies), 0, 1)
        self.assertTrue(coverage["otc_missing"])
        self.assertFalse(coverage["trustworthy"])

    def test_close_fallback_without_otc_is_untrustworthy(self):
        companies = _market(LISTED_MIN_UNIVERSE, 0)
        coverage = close_coverage(_quotes_for(companies), companies)
        self.assertTrue(coverage["otc_missing"])
        self.assertFalse(coverage["trustworthy"])
        self.assertEqual(coverage["source"], "close")


class CompanyListFallbackTests(unittest.TestCase):
    def test_otc_failure_then_csv_recovery(self):
        listed_rows = [{"公司代號": str(1101 + i), "公司簡稱": f"L{i}", "產業別": "24"} for i in range(LISTED_MIN_UNIVERSE)]
        csv_lines = ["出表日期,公司代號,公司名稱,公司簡稱,產業別"]
        for i in range(OTC_MIN_UNIVERSE):
            csv_lines.append(f"1151228,{5000 + i},O{i},O{i},24")
        csv_text = "\n".join(csv_lines)

        def fake_json(url, timeout=30):
            if "t187ap03_L" in url:
                return listed_rows
            raise RuntimeError("HTTP Error 525")

        with patch.object(tw_data, "fetch_json", side_effect=fake_json), patch.object(
            tw_data, "fetch_text", return_value=csv_text
        ), patch.object(tw_data, "COMPANY_CACHE", Path(tempfile.mkdtemp()) / "tw_companies.json"), patch.object(
            tw_data.time, "sleep", return_value=None
        ):
            companies, notes = load_companies()
        listed = sum(1 for info in companies.values() if info["ex"] == "tse")
        otc = sum(1 for info in companies.values() if info["ex"] == "otc")
        self.assertGreaterEqual(listed, LISTED_MIN_UNIVERSE)
        self.assertGreaterEqual(otc, OTC_MIN_UNIVERSE)
        self.assertTrue(any("CSV" in note and "2026-12-28" in note for note in notes))

    def test_stale_disk_fallback_discloses_date(self):
        disk_dir = Path(tempfile.mkdtemp())
        cache_path = disk_dir / "tw_companies.json"
        companies = _market(LISTED_MIN_UNIVERSE, OTC_MIN_UNIVERSE)
        cache_path.write_text(
            json.dumps(
                {
                    "saved_at": "2026-12-28 18:00:00",
                    "listed_date": "2026-12-28",
                    "otc_date": "2026-12-28",
                    "companies": companies,
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        def fake_json(url, timeout=30):
            if "t187ap03_L" in url:
                return [
                    {"公司代號": str(1101 + i), "公司簡稱": f"L{i}", "產業別": "24"}
                    for i in range(LISTED_MIN_UNIVERSE)
                ]
            raise RuntimeError("HTTP Error 525")

        with patch.object(tw_data, "fetch_json", side_effect=fake_json), patch.object(
            tw_data, "fetch_text", side_effect=RuntimeError("csv down")
        ), patch.object(tw_data, "COMPANY_CACHE", cache_path), patch.object(
            tw_data.time, "sleep", return_value=None
        ):
            loaded, notes = load_companies()
        otc = sum(1 for info in loaded.values() if info["ex"] == "otc")
        self.assertGreaterEqual(otc, OTC_MIN_UNIVERSE)
        self.assertTrue(any("上次完整資料" in note and "2026-12-28" in note for note in notes))


class StaleSectorDisclosureTests(unittest.TestCase):
    def test_stale_snapshot_is_disclosed(self):
        snapshot = {
            "generated_at": "2026-12-29 13:00:00",
            "quote_date": "2026-12-29",
            "coverage": {"trustworthy": True, "otc_missing": False},
            "rankings_valid": True,
            "notes": [],
            "sectors": [{"name": "x"}],
            "status": "ready",
            "total_value": 1,
        }
        with patch.object(tw_sectors, "_start_refresh", return_value=True), patch.object(
            tw_sectors.CACHE, "_fresh", return_value=None
        ):
            tw_sectors._BOARD["payload"] = snapshot
            tw_sectors._BOARD["status"] = "ready"
            tw_sectors._BOARD["error"] = ""
            payload = tw_sectors.get_tw_sectors()
        self.assertTrue(payload["refreshing"])
        self.assertEqual(payload["generated_at"], "2026-12-29 13:00:00")
        self.assertTrue(any("仍顯示" in note and "13:00:00" in note for note in payload["notes"]))
        tw_sectors._BOARD["payload"] = None
        tw_sectors._BOARD["status"] = "idle"


if __name__ == "__main__":
    unittest.main()
