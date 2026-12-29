"""Institution flows and market status must come from one snapshot."""

from __future__ import annotations

import time
import unittest
from datetime import datetime
from unittest.mock import patch

import data_api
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
        industry = "半導體" if i < 450 else "電子零組件"
        found[str(1101 + i)] = {"name": f"L{i}", "industry": industry, "ex": "tse", "market": "上市"}
    for i in range(500):
        industry = "半導體" if i < 250 else "電子零組件"
        found[str(5001 + i)] = {"name": f"O{i}", "industry": industry, "ex": "otc", "market": "上櫃"}
    return found


def _flows(companies, market):
    found = {}
    for code, info in companies.items():
        if market == "listed" and info["ex"] != "tse":
            continue
        if market == "otc" and info["ex"] != "otc":
            continue
        found[code] = {"foreign_shares": 10, "trust_shares": 2, "dealer_shares": 1, "inst_shares": 1000}
    return found


def _index_rows():
    rows = [{"date": f"2026-09-{(i % 28) + 1:02d}", "close": 20000 + i} for i in range(70)]
    rows[-1] = {"date": DAY, "close": 23000}
    return rows


class InstitutionSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.companies = _companies()
        self.listed_ready = False
        self.otc_ready = True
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

    def _listed_institutions(self, day):
        if not self.listed_ready:
            raise RuntimeError("HTTP Error 307")
        return DAY, _flows(self.companies, "listed")

    def _otc_institutions(self, day):
        if not self.otc_ready:
            raise RuntimeError("HTTP Error 307")
        return DAY, _flows(self.companies, "otc")

    def _patches(self):
        return [
            patch.object(tw_sectors, "datetime", _FixedDateTime),
            patch.object(tw_sectors, "get_companies", lambda: (self.companies, [])),
            patch.object(tw_sectors, "load_official_close", side_effect=self._official_close),
            patch.object(tw_sectors, "load_baseline", lambda _date: ({code: 70_000_000 for code in self.companies}, "2026-12-28", [])),
            patch.object(tw_sectors, "load_history", lambda _date, _count=10: []),
            patch.object(tw_sectors, "load_themes", lambda: {"as_of": "2026-12-24", "themes": []}),
            patch.object(tw_sectors, "load_inst_streaks", lambda _date: {}),
            patch.object(tw_sectors, "load_futures", side_effect=RuntimeError("skip")),
            patch.object(tw_sectors, "load_index_quote", side_effect=RuntimeError("skip")),
            patch.object(tw_sectors, "load_index_range", side_effect=RuntimeError("skip")),
            patch.object(tw_sectors, "latest_night_tx", lambda: None),
            patch.object(tw_sectors, "load_twii_closes", side_effect=_index_rows),
            patch.object(tw_sectors, "load_otc_closes", side_effect=_index_rows),
            patch.object(tw_sectors, "start_official_otc_fetch"),
            patch.object(tw_sectors, "retry_missing_institutions"),
            patch.object(tw_data, "retry_missing_institutions"),
            patch.object(tw_data, "load_listed_institutions", side_effect=self._listed_institutions),
            patch.object(tw_data, "load_otc_institutions", side_effect=self._otc_institutions),
            patch.object(tw_sectors, "_after_close_now", lambda: True),
        ]

    def _sector(self, payload, name):
        return next(item for item in payload["sectors"] if item["name"] == name)

    def _clean_sums(self):
        self.listed_ready = True
        self.otc_ready = True
        tw_data._INST_KEEP.clear()
        CACHE._items.clear()
        tw_sectors._LAST_BUILD.clear()
        payload = tw_sectors.build_tw_sectors()
        return {
            "半導體": self._sector(payload, "半導體")["inst_value"],
            "電子零組件": self._sector(payload, "電子零組件")["inst_value"],
        }

    def _assert_complete(self, payload, expected):
        self.assertTrue(payload.get("has_institutions"))
        self.assertTrue(payload.get("institutions_listed"))
        self.assertTrue(payload.get("institutions_otc"))
        self.assertEqual(self._sector(payload, "半導體")["inst_value"], expected["半導體"])
        self.assertEqual(self._sector(payload, "電子零組件")["inst_value"], expected["電子零組件"])
        self.assertFalse(any("上市法人" in str(note) or "上櫃法人" in str(note) or str(note).startswith("法人資料") for note in payload.get("notes") or []))

    def _arrive_after_load(self, market):
        real = tw_sectors.load_institutions

        def wrapped(day):
            found, notes = real(day)
            tw_data._remember_institutions(day, market, day, _flows(self.companies, market))
            return found, notes

        return wrapped

    def test_listed_arrival_between_load_and_status_matches_clean_build(self):
        patches = self._patches()
        for item in patches:
            item.start()
        try:
            expected = self._clean_sums()
            self.listed_ready = False
            tw_data._INST_KEEP.clear()
            CACHE._items.clear()
            tw_sectors._LAST_BUILD.clear()
            with patch.object(tw_sectors, "load_institutions", side_effect=self._arrive_after_load("listed")):
                payload = tw_sectors.build_tw_sectors()
        finally:
            for item in patches:
                item.stop()
        self._assert_complete(payload, expected)

    def test_otc_arrival_between_load_and_status_matches_clean_build(self):
        self.listed_ready = True
        self.otc_ready = False
        patches = self._patches()
        for item in patches:
            item.start()
        try:
            expected = self._clean_sums()
            self.listed_ready = True
            self.otc_ready = False
            tw_data._INST_KEEP.clear()
            CACHE._items.clear()
            tw_sectors._LAST_BUILD.clear()
            with patch.object(tw_sectors, "load_institutions", side_effect=self._arrive_after_load("otc")):
                payload = tw_sectors.build_tw_sectors()
        finally:
            for item in patches:
                item.stop()
        self._assert_complete(payload, expected)

    def test_data_api_uses_one_institution_snapshot(self):
        self.listed_ready = False
        patches = self._patches()
        for item in patches:
            item.start()
        real = data_api.load_institutions

        def wrapped(day):
            found, notes = real(day)
            tw_data._remember_institutions(day, "listed", day, _flows(self.companies, "listed"))
            return found, notes

        try:
            CACHE._items["tw:screen"] = (time.time(), {"status": "ready", "quote_date": DAY, "inst_date": DAY})
            CACHE._items["us:sectors"] = (time.time(), {"status": "ready", "sectors": [], "fine": [], "last_day": ""})
            with patch.object(data_api, "get_companies", lambda: (self.companies, [])), patch.object(
                data_api, "get_tw_sectors", lambda: {"status": "ready", "quote_date": DAY, "coverage": {}, "notes": [], "sectors": [], "themes": []}
            ), patch.object(data_api, "load_institutions", side_effect=wrapped):
                snapshot = data_api.build_data_snapshot(["1101"])
        finally:
            for item in patches:
                item.stop()
        row = snapshot["symbols"]["1101"]
        self.assertTrue(row.get("institutions_available"))
        self.assertIsNotNone(row.get("institutions"))

    def _refresh_with_arrival(self, stage):
        if stage == "build_tw_sectors":
            with patch.object(tw_sectors, "load_institutions", side_effect=self._arrive_after_load("listed")):
                tw_sectors._refresh_sectors_background()
            return tw_sectors._BOARD["payload"]

        real = getattr(tw_sectors, stage)

        def wrapped(*args, **kwargs):
            tw_data._remember_institutions(DAY, "listed", DAY, _flows(self.companies, "listed"))
            return real(*args, **kwargs)

        with patch.object(tw_sectors, stage, side_effect=wrapped):
            tw_sectors._refresh_sectors_background()
        return tw_sectors._BOARD["payload"]

    def test_listed_arrival_during_each_refresh_stage(self):
        patches = self._patches()
        for item in patches:
            item.start()
        try:
            expected = self._clean_sums()
            for stage in (
                "build_tw_sectors",
                "choose_snapshot",
                "apply_same_day_institutions",
                "_keep_same_day_sections",
                "_publish_board",
            ):
                self.listed_ready = False
                tw_data._INST_KEEP.clear()
                CACHE._items.clear()
                tw_sectors._LAST_BUILD.clear()
                tw_sectors._BOARD.update({"status": "idle", "stage": "", "progress": {}, "payload": None, "error": "", "started_at": "", "updated_at": ""})
                payload = self._refresh_with_arrival(stage)
                self._assert_complete(payload, expected)
        finally:
            for item in patches:
                item.stop()


if __name__ == "__main__":
    unittest.main()
