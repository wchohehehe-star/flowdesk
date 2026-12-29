"""Taiwan live-quote batching, retries, and coverage."""

from __future__ import annotations

import unittest

from tw_data import MIS_BATCH, coverage_report, load_live_quotes
from tw_sectors import build_tw_sectors


def _companies(count: int = 120) -> dict[str, dict]:
    found = {}
    for i in range(count):
        code = f"{1101 + i}"
        found[code] = {
            "name": f"測試{code}",
            "industry": "半導體",
            "ex": "tse" if i < count * 3 // 4 else "otc",
            "market": "上市" if i < count * 3 // 4 else "上櫃",
        }
    return found


def _payload_for(batch: list[str]) -> dict:
    rows = []
    for channel in batch:
        code = channel.split("_", 1)[1].split(".", 1)[0]
        rows.append(
            {
                "c": code,
                "z": "100",
                "y": "99",
                "o": "99.5",
                "h": "101",
                "l": "98",
                "v": "10",
                "d": "20261229",
                "t": "10:00:00",
                "n": code,
                "ex": "tse" if channel.startswith("tse_") else "otc",
            }
        )
    return {"msgArray": rows, "rtcode": "0000"}


class QuoteBatchTests(unittest.TestCase):
    def test_failed_batch_is_retried_and_recovers(self):
        companies = _companies(1600)
        calls = {"n": 0}

        def fetch_batch(batch):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("empty body status=200 bytes=21 size=50")
            return _payload_for(batch)

        quotes, quote_date, quote_time, notes, coverage = load_live_quotes(
            companies, fetch_batch=fetch_batch, sleeper=lambda _seconds: None
        )
        self.assertEqual(len(quotes), len(companies))
        self.assertEqual(quote_date, "2026-12-29")
        self.assertEqual(quote_time, "10:00:00")
        self.assertTrue(coverage["trustworthy"])
        self.assertEqual(coverage["failed_batches"], 0)
        self.assertGreaterEqual(calls["n"], 2)
        self.assertFalse(any("覆蓋不足" in note for note in notes))

    def test_persistent_batch_failure_marks_coverage_untrustworthy(self):
        companies = _companies(1600)

        def fetch_batch(batch):
            if batch[0].endswith("1101.tw"):
                return _payload_for(batch)
            raise TimeoutError("The read operation timed out")

        quotes, _date, _time, notes, coverage = load_live_quotes(
            companies, fetch_batch=fetch_batch, sleeper=lambda _seconds: None
        )
        self.assertLess(coverage["ratio"], 0.5)
        self.assertFalse(coverage["trustworthy"])
        self.assertGreater(coverage["failed_batches"], 0)
        self.assertTrue(any("覆蓋不足" in note for note in notes))
        self.assertEqual(len(quotes), MIS_BATCH)
        self.assertTrue(coverage["listed_missing"] or coverage["otc_missing"] or coverage["ratio"] < 0.5)

    def test_coverage_report_rejects_the_live_site_symptom(self):
        companies = _companies(1999)
        quotes = {code: {"price": 10} for code in list(companies)[-49:]}
        coverage = coverage_report(companies, quotes, failed_batches=13, batch_count=14)
        self.assertFalse(coverage["trustworthy"])
        self.assertLess(coverage["ratio"], 0.03)


class LowCoverageUiPayloadTests(unittest.TestCase):
    def test_build_tw_sectors_marks_rankings_invalid_when_coverage_is_low(self):
        companies = _companies(80)

        def fake_companies():
            return companies, []

        def fake_quotes(_companies):
            quotes = {
                "1101": {
                    "price": 10,
                    "prev": 10,
                    "open": 10,
                    "high": 10,
                    "low": 10,
                    "value": 1_000_000,
                }
            }
            coverage = coverage_report(companies, quotes, failed_batches=2, batch_count=2)
            notes = ["即時行情覆蓋不足：讀到 1 / 80 檔。全市場成交、漲跌家數和族群排名目前不可信。"]
            return quotes, "2026-12-29", "11:49:00", notes, coverage

        import tw_sectors

        original = {
            "get_companies": tw_sectors.get_companies,
            "load_companies": tw_sectors.load_companies,
            "load_live_quotes": tw_sectors.load_live_quotes,
            "load_baseline": tw_sectors.load_baseline,
            "load_history": tw_sectors.load_history,
            "load_themes": tw_sectors.load_themes,
            "load_index_quote": tw_sectors.load_index_quote,
            "load_index_range": tw_sectors.load_index_range,
            "latest_night_tx": tw_sectors.latest_night_tx,
            "load_futures": tw_sectors.load_futures,
            "load_twii_closes": tw_sectors.load_twii_closes,
            "load_otc_closes": tw_sectors.load_otc_closes,
            "load_inst_streaks": tw_sectors.load_inst_streaks,
            "_after_close_now": tw_sectors._after_close_now,
        }
        tw_sectors.get_companies = fake_companies
        tw_sectors.load_companies = fake_companies
        tw_sectors.load_live_quotes = fake_quotes
        tw_sectors.load_baseline = lambda _date: ({}, None, [])
        tw_sectors.load_history = lambda _date, _count=10: []
        tw_sectors.load_themes = lambda: {"as_of": "2026-12-24", "themes": []}
        tw_sectors.load_index_quote = lambda: (_ for _ in ()).throw(RuntimeError("skip"))
        tw_sectors.load_index_range = lambda: (_ for _ in ()).throw(RuntimeError("skip"))
        tw_sectors.latest_night_tx = lambda: None
        tw_sectors.load_futures = lambda: (_ for _ in ()).throw(RuntimeError("skip"))
        tw_sectors.load_twii_closes = lambda: (_ for _ in ()).throw(RuntimeError("skip"))
        tw_sectors.load_otc_closes = lambda: (_ for _ in ()).throw(RuntimeError("skip"))
        tw_sectors.load_inst_streaks = lambda _date: {}
        tw_sectors._after_close_now = lambda: False
        try:
            from common import CACHE

            CACHE._items.clear()
            payload = build_tw_sectors()
        finally:
            for name, value in original.items():
                setattr(tw_sectors, name, value)
            from common import CACHE

            CACHE._items.clear()

        self.assertFalse(payload["rankings_valid"])
        self.assertFalse(payload["coverage"]["trustworthy"])
        self.assertTrue(any("覆蓋不足" in note or "暫不可用" in note for note in payload["notes"]))


if __name__ == "__main__":
    unittest.main()
