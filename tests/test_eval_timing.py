"""Integration-style checks that evaluation timing cannot use unpublished prices."""

from __future__ import annotations

import unittest

from eval_edge import build_tw_book, tw_forward
from eval_lib import TW_ROUND_TRIP_PCT, net_return


class TwBookTimingTests(unittest.TestCase):
    def test_forward_uses_next_session_open_on_adjusted_prices(self):
        panel = [
            {
                "date": "2024-01-02",
                "rows": {"2330": {"open": 100, "high": 101, "low": 99, "close": 100, "chg": 0.0, "value": 1e9, "shares": 1}},
                "inst": {},
            },
            {
                "date": "2024-01-03",
                "rows": {"2330": {"open": 110, "high": 111, "low": 109, "close": 110, "chg": 10.0, "value": 1e9, "shares": 1}},
                "inst": {},
            },
            {
                "date": "2024-01-04",
                "rows": {"2330": {"open": 110, "high": 112, "low": 109, "close": 111, "chg": 0.9091, "value": 1e9, "shares": 1}},
                "inst": {},
            },
            {
                "date": "2024-01-05",
                "rows": {"2330": {"open": 111, "high": 113, "low": 110, "close": 112, "chg": 0.9009, "value": 1e9, "shares": 1}},
                "inst": {},
            },
            {
                "date": "2024-01-08",
                "rows": {"2330": {"open": 112, "high": 114, "low": 111, "close": 113, "chg": 0.8929, "value": 1e9, "shares": 1}},
                "inst": {},
            },
            {
                "date": "2024-01-09",
                "rows": {"2330": {"open": 113, "high": 120, "low": 112, "close": 121, "chg": 7.0796, "value": 1e9, "shares": 1}},
                "inst": {},
            },
        ]
        book = build_tw_book(panel)
        ret = tw_forward(book, "2330", 0, 5)
        entry = book["series"]["2330"][1]["open"]
        exit_price = book["series"]["2330"][5]["close"]
        self.assertAlmostEqual(entry, 110.0)
        self.assertAlmostEqual(ret, (exit_price / entry - 1) * 100)
        leaked = (exit_price / book["series"]["2330"][0]["close"] - 1) * 100
        self.assertNotAlmostEqual(ret, leaked)
        self.assertAlmostEqual(net_return(ret, TW_ROUND_TRIP_PCT), ret - 0.585)

    def test_missing_next_session_is_not_skipped(self):
        panel = []
        dates = ["2024-01-02", "2024-01-03", "2024-01-04", "2024-01-05", "2024-01-08", "2024-01-09"]
        for i, day in enumerate(dates):
            rows = {}
            if i != 1:
                rows["2330"] = {"open": 10, "high": 10, "low": 10, "close": 10, "chg": 0.0, "value": 1e9, "shares": 1}
            panel.append({"date": day, "rows": rows, "inst": {}})
        book = build_tw_book(panel)
        self.assertIsNone(tw_forward(book, "2330", 0, 5))


if __name__ == "__main__":
    unittest.main()
