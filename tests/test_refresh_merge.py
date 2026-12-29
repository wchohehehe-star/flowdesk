"""Same-day close refresh must keep quotes, institutions, notes, and position."""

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
NEXT_DAY = "2026-12-30"


class _FixedDateTime(datetime):
    current = datetime(2026, 12, 29, 16, 0, tzinfo=TW_TZ)

    @classmethod
    def now(cls, tz=None):
        return cls.current


def _companies():
    found = {}
    for i in range(900):
        industry = "半導體" if i < 450 else "電子零組件"
        found[str(1101 + i)] = {"name": f"L{i}", "industry": industry, "ex": "tse", "market": "上市"}
    for i in range(500):
        industry = "半導體" if i < 250 else "電子零組件"
        found[str(5001 + i)] = {"name": f"O{i}", "industry": industry, "ex": "otc", "market": "上櫃"}
    return found


def _quote(price, source, value=80_000_000):
    return {
        "price": price,
        "prev": 100.0,
        "open": 100.0,
        "high": price,
        "low": 99.0,
        "value": value,
        "source": source,
    }


def _all_quotes(companies, source="official_close", price=102.0, drop=()):
    quotes = {}
    for code, info in companies.items():
        if code in drop:
            continue
        quote_source = source if info["ex"] == "tse" or source == "mis" else source
        quotes[code] = _quote(price, "mis" if info["ex"] == "otc" and source != "official_close" else quote_source)
    return quotes


def _flows(companies, market):
    found = {}
    for code, info in companies.items():
        if market == "listed" and info["ex"] != "tse":
            continue
        if market == "otc" and info["ex"] != "otc":
            continue
        found[code] = {"foreign_shares": 10, "trust_shares": 2, "dealer_shares": 1, "inst_shares": 1000}
    return found


def _index_rows(day):
    rows = []
    for i in range(70):
        rows.append({"date": f"2026-10-{(i % 28) + 1:02d}", "close": 20000 + i})
    rows[-1] = {"date": day, "close": 23000}
    return rows


class RefreshMergeTests(unittest.TestCase):
    def setUp(self):
        self.companies = _companies()
        self.listed_ready = False
        self.quote_day = DAY
        self.drop = set()
        self.quote_source = "mis"
        self.quote_price = 102.0
        self.live = False
        self.fail_index = False
        CACHE._items.clear()
        tw_sectors._BOARD.update({"status": "idle", "stage": "", "progress": {}, "payload": None, "error": "", "started_at": "", "updated_at": ""})
        tw_sectors._REFRESHING = False
        tw_sectors._SECTION_JOB.update({"running": False, "delay": 15.0, "next_at": 0.0, "quote_date": ""})
        tw_sectors._LAST_BUILD.clear()
        tw_sectors._POSITION_KEEP.update({"date": "", "position": None, "as_of": ""})
        tw_data._INST_KEEP.clear()
        tw_data._INST_RETRYING.clear()
        tw_data._INST_RETRY.update({"delay": 30.0, "next_at": 0.0, "day": ""})
        tw_data._CLOSE_KEEP.clear()
        tw_data._CLOSE_QUOTES.clear()
        _FixedDateTime.current = datetime(2026, 12, 29, 16, 0, tzinfo=TW_TZ)

    def _official_close(self, day, companies, on_listed=None, on_otc=None, on_official=None):
        quotes = _all_quotes(companies, source=self.quote_source, price=self.quote_price, drop=self.drop)
        coverage = coverage_report(companies, quotes, 0, 0)
        coverage["source"] = "official_close+mis_otc"
        coverage["listed_date"] = self.quote_day
        coverage["otc_date"] = self.quote_day
        coverage["otc_source"] = "mis_fallback"
        return quotes, self.quote_day, "收盤", ["上櫃先用 MIS 最後行情。這不是櫃買官方收盤統計。"], coverage

    def _live_quotes(self, companies):
        quotes = _all_quotes(companies, source="mis", price=self.quote_price, drop=self.drop)
        coverage = coverage_report(companies, quotes, 0, 0)
        coverage["source"] = "mis"
        return quotes, self.quote_day, "10:15:00", [], coverage

    def _listed_institutions(self, day):
        if not self.listed_ready:
            raise RuntimeError("很抱歉，沒有符合條件的資料!")
        return self.quote_day, _flows(self.companies, "listed")

    def _otc_institutions(self, day):
        return self.quote_day, _flows(self.companies, "otc")

    def _twii(self):
        if self.fail_index:
            raise RuntimeError("yahoo down")
        return _index_rows(self.quote_day)

    def _otc_closes(self):
        if self.fail_index:
            raise RuntimeError("tpex index down")
        return _index_rows(self.quote_day)

    def _patches(self):
        return [
            patch.object(tw_sectors, "datetime", _FixedDateTime),
            patch.object(tw_data, "datetime", _FixedDateTime),
            patch.object(tw_sectors, "get_companies", lambda: (self.companies, [])),
            patch.object(tw_sectors, "load_official_close", side_effect=self._official_close),
            patch.object(tw_sectors, "load_live_quotes", side_effect=self._live_quotes),
            patch.object(tw_sectors, "load_baseline", lambda _date: ({code: 70_000_000 for code in self.companies}, "2026-12-28", [])),
            patch.object(tw_sectors, "load_history", lambda _date, _count=10: []),
            patch.object(tw_sectors, "load_themes", lambda: {"as_of": "2026-12-24", "themes": []}),
            patch.object(tw_sectors, "load_inst_streaks", lambda _date: {}),
            patch.object(tw_sectors, "load_futures", side_effect=RuntimeError("skip")),
            patch.object(tw_sectors, "load_index_quote", side_effect=RuntimeError("skip")),
            patch.object(tw_sectors, "load_index_range", side_effect=RuntimeError("skip")),
            patch.object(tw_sectors, "latest_night_tx", lambda: None),
            patch.object(tw_sectors, "load_twii_closes", side_effect=self._twii),
            patch.object(tw_sectors, "load_otc_closes", side_effect=self._otc_closes),
            patch.object(tw_sectors, "start_official_otc_fetch"),
            patch.object(tw_sectors, "retry_missing_institutions"),
            patch.object(tw_data, "load_listed_institutions", side_effect=self._listed_institutions),
            patch.object(tw_data, "load_otc_institutions", side_effect=self._otc_institutions),
            patch.object(tw_sectors, "_after_close_now", lambda: not self.live),
        ]

    def _refresh(self):
        tw_sectors._refresh_sectors_background()
        return tw_sectors._BOARD["payload"]

    def _sector(self, payload, name):
        return next(item for item in payload["sectors"] if item["name"] == name)

    def test_smaller_second_pull_keeps_quotes_and_applies_listed_institutions(self):
        patches = self._patches()
        for item in patches:
            item.start()
        try:
            first = self._refresh()
            self.assertEqual(first["coverage"]["received"], 1400)
            self.assertFalse(first["has_institutions"])
            self.assertTrue(any("缺上市" in note for note in first["notes"]))
            self.listed_ready = True
            self.drop = set(list(self.companies)[-24:])
            second = self._refresh()
            self.drop = set()
            clean = tw_sectors.build_tw_sectors()
        finally:
            for item in patches:
                item.stop()
        self.assertEqual(second["coverage"]["received"], 1400)
        self.assertTrue(second["has_institutions"])
        self.assertTrue(second["institutions_listed"])
        self.assertEqual(second["coverage"].get("filled_from_earlier"), 24)
        self.assertTrue(any("沿用同日稍早的收盤行情" in note for note in second["notes"]))
        self.assertFalse(any("缺上市" in note for note in second["notes"]))
        self.assertFalse(any(note.startswith("法人資料") or "上市法人" in note or "上櫃法人" in note for note in second["notes"]))
        for name in ("半導體", "電子零組件"):
            self.assertIsNotNone(self._sector(second, name)["inst_value"])
            self.assertEqual(self._sector(second, name)["inst_value"], self._sector(clean, name)["inst_value"])
        self.assertEqual(len(second["notes"]), len(set(second["notes"])))

    def test_repeated_refreshes_do_not_duplicate_notes(self):
        patches = self._patches()
        for item in patches:
            item.start()
        try:
            self._refresh()
            self.drop = set(list(self.companies)[-24:])
            notes = []
            for _ in range(3):
                payload = self._refresh()
                notes.append(list(payload["notes"]))
        finally:
            for item in patches:
                item.stop()
        for group in notes:
            self.assertEqual(len(group), len(set(group)))
        kept = [note for note in notes[-1] if note.startswith("這次更新讀到的檔數比較少")]
        self.assertLessEqual(len(kept), 1)

    def test_new_date_does_not_reuse_old_quotes_or_institutions(self):
        patches = self._patches()
        for item in patches:
            item.start()
        try:
            self.listed_ready = True
            first = self._refresh()
            self.assertTrue(first["has_institutions"])
            _FixedDateTime.current = datetime(2026, 12, 30, 16, 0, tzinfo=TW_TZ)
            self.quote_day = NEXT_DAY
            self.listed_ready = False
            self.drop = set(list(self.companies)[-24:])
            tw_data._INST_KEEP.clear()
            second = self._refresh()
        finally:
            for item in patches:
                item.stop()
        self.assertEqual(second["quote_date"], NEXT_DAY)
        self.assertEqual(second["coverage"]["received"], 1376)
        self.assertFalse(second["has_institutions"])
        self.assertFalse(any("沿用同日稍早的收盤行情" in note for note in second["notes"]))

    def test_live_session_does_not_fill_from_old_quotes(self):
        self.live = True
        _FixedDateTime.current = datetime(2026, 12, 29, 10, 15, tzinfo=TW_TZ)
        patches = self._patches()
        for item in patches:
            item.start()
        try:
            first = self._refresh()
            self.assertEqual(first["coverage"]["received"], 1400)
            self.drop = set(list(self.companies)[-24:])
            CACHE._items.pop("tw:live-quotes", None)
            second = self._refresh()
            built = dict(tw_sectors._LAST_BUILD)
        finally:
            for item in patches:
                item.stop()
        self.assertTrue(second["live"])
        self.assertEqual(len(built.get("quotes") or {}), 1376)
        self.assertFalse(any("沿用同日稍早的收盤行情" in note for note in built.get("notes") or []))
        self.assertEqual(tw_data.kept_close_quotes(DAY), {})

    def test_official_quote_is_not_replaced_by_mis(self):
        patches = self._patches()
        for item in patches:
            item.start()
        try:
            self.quote_source = "official_close"
            self.quote_price = 110.0
            first = self._refresh()
            leader = self._sector(first, "半導體")["leader"]["code"]
            self.quote_source = "mis"
            self.quote_price = 90.0
            second = self._refresh()
        finally:
            for item in patches:
                item.stop()
        stock = next(item for item in self._sector(second, "半導體")["stocks"] if item["code"] == leader)
        self.assertEqual(stock["price"], 110.0)
        kept = tw_data.kept_close_quotes(DAY)[leader]
        self.assertEqual(kept["price"], 110.0)
        self.assertEqual(kept["source"], "official_close")

    def test_failed_index_fetch_keeps_same_date_position(self):
        patches = self._patches()
        for item in patches:
            item.start()
        try:
            first = self._refresh()
            self.assertIsNotNone(first.get("position"))
            stamp = first["position"].get("as_of") or first["generated_at"]
            self.fail_index = True
            CACHE._items.pop("tw:twii-closes", None)
            CACHE._items.pop("tw:otc-closes", None)
            second = self._refresh()
        finally:
            for item in patches:
                item.stop()
        self.assertIsNotNone(second.get("position"))
        self.assertEqual(second["position"]["level"], first["position"]["level"])
        self.assertIn(stamp, second["position"].get("detail") or "")
        self.assertTrue(any("持股水位沿用" in note for note in second["notes"]))

    def test_institution_retry_rebuilds_without_another_refresh(self):
        patches = self._patches()
        started = []
        for item in patches:
            if getattr(item, "attribute", "") == "retry_missing_institutions":
                continue
            item.start()
            started.append(item)
        try:
            first = self._refresh()
            self.assertFalse(first["has_institutions"])
            self.listed_ready = True
            tw_data._INST_RETRY.update({"delay": 0.0, "next_at": 0.0, "day": DAY})
            tw_data.retry_missing_institutions(DAY)
            deadline = time.time() + 3
            payload = tw_sectors._BOARD["payload"]
            while time.time() < deadline and not payload.get("has_institutions"):
                time.sleep(0.05)
                payload = tw_sectors._BOARD["payload"]
        finally:
            for item in started:
                item.stop()
        self.assertTrue(payload["has_institutions"])
        self.assertIsNotNone(self._sector(payload, "半導體")["inst_value"])
        self.assertFalse(any("缺上市" in note for note in payload["notes"]))


if __name__ == "__main__":
    unittest.main()
