"""Listed and OTC institutional data must stay separate."""

from __future__ import annotations

import unittest
from datetime import date, datetime
from unittest.mock import patch

import tw_data
import tw_sectors
from common import TW_TZ


def _flows(code):
    return {code: {"foreign_shares": 1, "trust_shares": 1, "dealer_shares": 1, "inst_shares": 10}}


class InstitutionMarketTests(unittest.TestCase):
    def setUp(self):
        tw_data._INST_KEEP.clear()
        tw_data._INST_RETRYING.clear()

    def test_listed_missing_is_not_complete(self):
        with patch.object(tw_data, "load_listed_institutions", side_effect=RuntimeError("timeout")), patch.object(
            tw_data, "load_otc_institutions", return_value=("2026-12-29", _flows("6488"))
        ), patch.object(tw_data, "retry_missing_institutions"):
            found, notes = tw_data.load_institutions("2026-12-29")
        status = tw_data.institution_status("2026-12-29")
        self.assertFalse(status["listed_ok"])
        self.assertTrue(status["otc_ok"])
        self.assertFalse(status["complete"])
        self.assertIn("6488", found)
        self.assertNotIn("2330", found)
        self.assertTrue(any("上市" in note for note in notes))

    def test_otc_missing_is_not_complete(self):
        with patch.object(tw_data, "load_listed_institutions", return_value=("2026-12-29", _flows("2330"))), patch.object(
            tw_data, "load_otc_institutions", side_effect=RuntimeError("timeout")
        ), patch.object(tw_data, "retry_missing_institutions"):
            found, notes = tw_data.load_institutions("2026-12-29")
        status = tw_data.institution_status("2026-12-29")
        self.assertTrue(status["listed_ok"])
        self.assertFalse(status["otc_ok"])
        self.assertIn("2330", found)
        self.assertTrue(any("上櫃" in note for note in notes))

    def test_both_markets_present(self):
        with patch.object(tw_data, "load_listed_institutions", return_value=("2026-12-29", _flows("2330"))), patch.object(
            tw_data, "load_otc_institutions", return_value=("2026-12-29", _flows("6488"))
        ):
            found, notes = tw_data.load_institutions("2026-12-29")
        self.assertTrue(tw_data.institution_status("2026-12-29")["complete"])
        self.assertEqual(set(found), {"2330", "6488"})
        self.assertEqual(notes, [])

    def test_kept_market_is_reused_and_missing_market_can_recover(self):
        tw_data._remember_institutions("2026-12-29", "listed", "2026-12-29", _flows("2330"))
        with patch.object(tw_data, "load_listed_institutions", side_effect=AssertionError("listed should be reused")), patch.object(
            tw_data, "load_otc_institutions", return_value=("2026-12-29", _flows("6488"))
        ):
            found, notes = tw_data.load_institutions("2026-12-29")
        self.assertTrue(tw_data.institution_status("2026-12-29")["complete"])
        self.assertEqual(set(found), {"2330", "6488"})
        self.assertEqual(notes, [])

    def test_sector_total_is_null_when_one_market_is_missing(self):
        stocks = [
            {"code": "2330", "name": "台積電", "value": 100, "change_pct": 1, "pressure": 10, "prev_value": 90, "inst_value": 50, "inst_missing": False, "price": 1},
            {"code": "6488", "name": "環球晶", "value": 80, "change_pct": 1, "pressure": 10, "prev_value": 70, "inst_value": None, "inst_missing": True, "price": 1},
        ]
        sector = tw_sectors.summarize_group("電子", stocks, 180, 180, 160, True, 1)
        self.assertIsNone(sector["inst_value"])

    def test_ready_board_is_not_downgraded_to_preliminary(self):
        ready = {
            "quote_date": "2026-12-29",
            "quote_time": "收盤",
            "status": "ready",
            "data_source": "official_close",
            "coverage": {"received": 1988},
            "sectors": [{"name": "x"}],
            "up": 10,
            "down": 4,
            "temperature": {"score": 70},
        }
        preliminary = dict(ready, status="preliminary", generated_at="later")
        chosen = tw_sectors.choose_snapshot(ready, preliminary)
        self.assertEqual(chosen["status"], "ready")


class _FixedDateTime(datetime):
    current = datetime(2026, 12, 29, 16, 0, tzinfo=TW_TZ)

    @classmethod
    def now(cls, tz=None):
        return cls.current


def _closing_board(quote_date, institutions=True):
    return {
        "market": "tw",
        "status": "ready",
        "live": False,
        "quote_date": quote_date,
        "quote_time": "收盤",
        "generated_at": f"{quote_date} 16:30:00",
        "has_institutions": institutions,
        "coverage": {"trustworthy": True, "received": 1988, "otc_source": "official_close"},
        "sectors": [{"name": "x"}],
        "notes": [],
        "up": 10,
        "down": 4,
        "temperature": {"score": 70, "label": "偏熱"},
    }


class AfterCloseReuseTests(unittest.TestCase):
    def setUp(self):
        tw_sectors.CACHE._items.clear()
        tw_sectors._BOARD.update({"status": "ready", "stage": "", "progress": {}, "payload": None, "error": "", "started_at": "", "updated_at": ""})
        tw_sectors._REFRESHING = False
        _FixedDateTime.current = datetime(2026, 12, 29, 16, 0, tzinfo=TW_TZ)

    def _serve(self, payload):
        tw_sectors._BOARD["payload"] = payload
        tw_sectors._BOARD["status"] = "ready"
        with patch.object(tw_sectors, "datetime", _FixedDateTime), patch.object(tw_sectors, "_start_refresh") as refresh:
            result = tw_sectors.get_tw_sectors()
        return result, refresh

    def test_same_day_complete_close_is_reused_after_ttl(self):
        result, refresh = self._serve(_closing_board("2026-12-29"))
        self.assertEqual(result["quote_date"], "2026-12-29")
        refresh.assert_not_called()

    def test_previous_day_complete_close_refreshes_but_stays_visible(self):
        result, refresh = self._serve(_closing_board("2026-12-28"))
        self.assertEqual(result["quote_date"], "2026-12-28")
        self.assertTrue(result.get("refreshing"))
        refresh.assert_called_once()

    def test_same_day_missing_institutions_refreshes_after_ttl(self):
        result, refresh = self._serve(_closing_board("2026-12-29", institutions=False))
        self.assertEqual(result["quote_date"], "2026-12-29")
        refresh.assert_called_once()


if __name__ == "__main__":
    unittest.main()
