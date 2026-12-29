"""Look-ahead and cost tests for the signal evaluation helpers."""

from __future__ import annotations

import unittest

from eval_lib import (
    TW_ROUND_TRIP_PCT,
    US_ROUND_TRIP_PCT,
    assert_no_same_bar_fill,
    block_bootstrap_mean_ci,
    chronological_split,
    forward_from_next_open,
    net_return,
    next_session_index,
    summarize_trades,
    verdict_from_oos,
)


def _bars():
    # Signal on day 0 close. Next open is 11, not day-0 close 10.
    return [
        {"date": "2024-01-02", "open": 9.0, "close": 10.0},
        {"date": "2024-01-03", "open": 11.0, "close": 12.0},
        {"date": "2024-01-04", "open": 12.0, "close": 12.5},
        {"date": "2024-01-05", "open": 12.5, "close": 13.0},
        {"date": "2024-01-08", "open": 13.0, "close": 13.5},
        {"date": "2024-01-09", "open": 13.5, "close": 14.0},
        {"date": "2024-01-10", "open": 14.0, "close": 15.0},
    ]


class ForwardReturnTests(unittest.TestCase):
    def test_enters_next_open_not_signal_close(self):
        bars = _bars()
        ret = forward_from_next_open(bars, 0, 5)
        # Entry 11 on day 1, exit close 14 on day 5 (index 5).
        self.assertAlmostEqual(ret, (14.0 / 11.0 - 1) * 100)
        same_bar = (bars[5]["close"] / bars[0]["close"] - 1) * 100
        self.assertNotAlmostEqual(ret, same_bar)
        leaked_open = (bars[5]["close"] / bars[0]["open"] - 1) * 100
        self.assertNotAlmostEqual(ret, leaked_open)

    def test_horizon_requires_future_bars(self):
        bars = _bars()
        self.assertIsNone(forward_from_next_open(bars, 5, 5))
        self.assertIsNone(forward_from_next_open(bars, 6, 1))

    def test_rejects_non_positive_open(self):
        bars = _bars()
        bars[1]["open"] = 0
        self.assertIsNone(forward_from_next_open(bars, 0, 5))

    def test_entry_must_follow_signal_date(self):
        assert_no_same_bar_fill("2024-01-02", "2024-01-03")
        with self.assertRaises(AssertionError):
            assert_no_same_bar_fill("2024-01-02", "2024-01-02")
        calendar = [b["date"] for b in _bars()]
        self.assertEqual(next_session_index(calendar, "2024-01-02"), 1)
        self.assertIsNone(next_session_index(calendar, "2024-01-10"))


class CostTests(unittest.TestCase):
    def test_taiwan_round_trip_matches_published_schedule(self):
        self.assertAlmostEqual(TW_ROUND_TRIP_PCT, 0.1425 * 2 + 0.3)
        self.assertAlmostEqual(net_return(1.0, TW_ROUND_TRIP_PCT), 1.0 - 0.585)

    def test_us_cost_is_applied(self):
        self.assertGreater(US_ROUND_TRIP_PCT, 0)
        self.assertAlmostEqual(net_return(0.4, US_ROUND_TRIP_PCT), 0.3)

    def test_summary_subtracts_cost_from_every_trade(self):
        trades = [
            {"date": "2024-01-02", "gross": 1.0, "excess_ew": 0.4, "excess_mkt": 0.2},
            {"date": "2024-01-02", "gross": 2.0, "excess_ew": 1.4, "excess_mkt": 1.2},
            {"date": "2024-01-03", "gross": -0.5, "excess_ew": -0.2, "excess_mkt": -0.1},
        ]
        summary = summarize_trades(trades, horizon=5, cost_pct=TW_ROUND_TRIP_PCT)
        self.assertEqual(summary["trades"], 3)
        self.assertEqual(summary["signal_dates"], 2)
        self.assertAlmostEqual(summary["mean_net"], round((1.0 + 2.0 - 0.5) / 3 - TW_ROUND_TRIP_PCT, 4))
        self.assertAlmostEqual(trades[0]["net"], 1.0 - TW_ROUND_TRIP_PCT)


class SplitAndVerdictTests(unittest.TestCase):
    def test_split_is_chronological_and_exclusive(self):
        ins, oos = chronological_split(
            ["2024-12-31", "2025-01-02", "2024-06-01", "2025-01-02"],
            "2025-01-01",
        )
        self.assertEqual(ins, ["2024-06-01", "2024-12-31"])
        self.assertEqual(oos, ["2025-01-02"])

    def test_verdict_requires_ci_above_zero(self):
        weak = {
            "signal_dates": 80,
            "trades": 200,
            "date_mean_excess_ew": 0.2,
            "ci_excess_ew": {"ci_low": -0.1, "ci_high": 0.5},
        }
        self.assertEqual(verdict_from_oos(weak, min_dates=40, min_trades=50), "看不出優勢")
        strong = dict(weak, ci_excess_ew={"ci_low": 0.05, "ci_high": 0.4})
        self.assertEqual(verdict_from_oos(strong, min_dates=40, min_trades=50), "有效")
        thin = dict(weak, signal_dates=10, trades=12)
        self.assertEqual(verdict_from_oos(thin, min_dates=40, min_trades=50), "資料不足")

    def test_bootstrap_ci_is_ordered(self):
        values = [0.1] * 30
        ci = block_bootstrap_mean_ci(values, block_size=5, draws=200, seed=1)
        self.assertLessEqual(ci["ci_low"], ci["mean"])
        self.assertGreaterEqual(ci["ci_high"], ci["mean"])


if __name__ == "__main__":
    unittest.main()
