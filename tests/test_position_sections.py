"""Position, futures, and session sections must not disappear silently."""

from __future__ import annotations

import time
import unittest
from datetime import datetime
from unittest.mock import patch

import tw_data
import tw_sectors
from common import CACHE, TW_TZ
from tw_data import coverage_report


DAY = "2026-12-29"


class _FixedDateTime(datetime):
    current = datetime(2026, 12, 29, 16, 0, tzinfo=TW_TZ)

    @classmethod
    def now(cls, tz=None):
        return cls.current


def _companies():
    found = {}
    for i in range(900):
        found[str(1101 + i)] = {"name": f"L{i}", "industry": "半導體", "ex": "tse", "market": "上市"}
    for i in range(500):
        found[str(5001 + i)] = {"name": f"O{i}", "industry": "電子零組件", "ex": "otc", "market": "上櫃"}
    return found


def _index_rows():
    rows = [{"date": f"2026-09-{(i % 28) + 1:02d}", "close": 20000 + i} for i in range(70)]
    rows[-1] = {"date": DAY, "close": 23000}
    return rows


class PositionSectionTests(unittest.TestCase):
    def setUp(self):
        self.companies = _companies()
        self.index_mode = "ok"
        CACHE._items.clear()
        tw_sectors._BOARD.update({"status": "idle", "stage": "", "progress": {}, "payload": None, "error": "", "started_at": "", "updated_at": ""})
        tw_sectors._REFRESHING = False
        tw_sectors._LAST_BUILD.clear()
        tw_sectors._POSITION_KEEP.update({"date": "", "position": None, "as_of": ""})
        tw_sectors._SECTION_JOB.update({"running": False, "delay": 15.0, "next_at": 0.0, "quote_date": ""})
        tw_data._INST_KEEP.clear()
        tw_data._CLOSE_KEEP.clear()
        tw_data._CLOSE_QUOTES.clear()
        _FixedDateTime.current = datetime(2026, 12, 29, 16, 0, tzinfo=TW_TZ)

    def _official_close(self, day, companies, on_listed=None, on_otc=None, on_official=None):
        quotes = {
            code: {"price": 102.0, "prev": 100.0, "open": 100.0, "high": 102.0, "low": 99.0, "value": 80_000_000, "source": "official_close"}
            for code in companies
        }
        coverage = coverage_report(companies, quotes, 0, 0)
        coverage["source"] = "official_close"
        coverage["listed_date"] = DAY
        coverage["otc_date"] = DAY
        coverage["otc_source"] = "official_close"
        return quotes, DAY, "收盤", [], coverage

    def _twii(self):
        if self.index_mode == "slow":
            time.sleep(9)
            return _index_rows()
        if self.index_mode == "502":
            raise RuntimeError("HTTP Error 502")
        return _index_rows()

    def _patches(self):
        flows = {code: {"foreign_shares": 1, "trust_shares": 1, "dealer_shares": 1, "inst_shares": 10} for code in self.companies}
        return [
            patch.object(tw_sectors, "datetime", _FixedDateTime),
            patch.object(tw_sectors, "get_companies", lambda: (self.companies, [])),
            patch.object(tw_sectors, "load_official_close", side_effect=self._official_close),
            patch.object(tw_sectors, "load_baseline", lambda _date: ({code: 70_000_000 for code in self.companies}, "2026-12-28", [])),
            patch.object(tw_sectors, "load_history", lambda _date, _count=10: []),
            patch.object(tw_sectors, "load_themes", lambda: {"as_of": "2026-12-24", "themes": []}),
            patch.object(tw_sectors, "load_inst_streaks", lambda _date: {}),
            patch.object(tw_sectors, "load_futures", side_effect=RuntimeError("futures skip")),
            patch.object(tw_sectors, "load_index_quote", side_effect=RuntimeError("skip")),
            patch.object(tw_sectors, "load_index_range", side_effect=RuntimeError("skip")),
            patch.object(tw_sectors, "latest_night_tx", lambda: None),
            patch.object(tw_sectors, "load_twii_closes", side_effect=self._twii),
            patch.object(tw_sectors, "load_otc_closes", side_effect=self._twii),
            patch.object(tw_sectors, "start_official_otc_fetch"),
            patch.object(tw_sectors, "retry_missing_institutions"),
            patch.object(tw_data, "load_listed_institutions", return_value=(DAY, flows)),
            patch.object(tw_data, "load_otc_institutions", return_value=(DAY, flows)),
            patch.object(tw_sectors, "_after_close_now", lambda: True),
        ]

    def _refresh(self):
        tw_sectors._refresh_sectors_background()
        return tw_sectors._BOARD["payload"]

    def _wait_position(self, ready=True, timeout=12):
        deadline = time.time() + timeout
        payload = tw_sectors._BOARD["payload"]
        while time.time() < deadline:
            payload = tw_sectors._BOARD["payload"] or {}
            position = payload.get("position") or {}
            if ready and position.get("status") == "ready":
                return payload
            if not ready and position.get("status") == "error":
                return payload
            time.sleep(0.05)
        return payload

    def test_timeout_publishes_board_with_loading_position(self):
        self.index_mode = "slow"
        patches = self._patches()
        for item in patches:
            item.start()
        try:
            payload = self._refresh()
            self.assertEqual(payload["status"], "ready")
            self.assertEqual((payload.get("position") or {}).get("status"), "loading")
            self.assertEqual((payload.get("position") or {}).get("level"), "讀取中")
            self.assertTrue(payload.get("sections_pending"))
            self.assertIsNotNone(payload.get("futures"))
            self.assertIsNotNone(payload.get("session_view"))
            self._wait_position(ready=True, timeout=12)
        finally:
            for item in patches:
                item.stop()

    def test_http_502_shows_unavailable_reason(self):
        self.index_mode = "502"
        patches = self._patches()
        for item in patches:
            item.start()
        try:
            payload = self._refresh()
            self.assertEqual(payload["status"], "ready")
            self.assertIsNotNone(payload.get("position"))
            final = self._wait_position(ready=False, timeout=3)
            position = final.get("position") or {}
            self.assertEqual(position.get("level"), "暫時讀不到")
            self.assertTrue(position.get("reason"))
            self.assertEqual((final.get("futures") or {}).get("status"), "error")
            self.assertTrue((final.get("session_view") or {}).get("reason") or (final.get("session_view") or {}).get("index") is None)
        finally:
            for item in patches:
                item.stop()

    def test_late_index_arrival_fills_same_date_position(self):
        self.index_mode = "slow"
        patches = self._patches()
        for item in patches:
            item.start()
        try:
            first = self._refresh()
            self.assertEqual((first.get("position") or {}).get("status"), "loading")
            self.index_mode = "ok"
            CACHE._items.pop("tw:twii-closes", None)
            CACHE._items.pop("tw:otc-closes", None)
            final = self._wait_position(ready=True, timeout=12)
        finally:
            for item in patches:
                item.stop()
        position = final.get("position") or {}
        self.assertEqual(final.get("quote_date"), DAY)
        self.assertEqual(position.get("status"), "ready")
        self.assertTrue(position.get("level"))
        self.assertNotEqual(position.get("level"), "讀取中")


if __name__ == "__main__":
    unittest.main()
