"""Official 2026-12-29 closes and institutional sums must match an independent recomputation."""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from tw_data import EXCLUDED_INDUSTRIES, _mis_price, _otc_field_index


FIXTURE = Path(__file__).resolve().parent / "fixtures" / "official_2026_12_29.json"
SECTORS = ("半導體", "電子零組件", "通信網路", "電機機械", "金融保險")


def recompute(fixture: dict) -> tuple[int, int, dict[str, float]]:
    companies = fixture["companies"]
    quotes = {}
    for row in fixture["listed"]:
        quotes[row["code"]] = row
    for row in fixture["otc"]:
        previous = row["close"] - row["change"]
        quotes[row["code"]] = {
            "close": row["close"],
            "change_pct": (row["change"] / previous * 100) if previous else 0.0,
            "value": row["trade_value"],
        }
    flows = dict(fixture["listed_inst"])
    flows.update(fixture["otc_inst"])
    up = down = 0
    sums = {name: 0.0 for name in SECTORS}
    for code, quote in quotes.items():
        info = companies.get(code)
        if not info or info.get("industry") in EXCLUDED_INDUSTRIES or quote["value"] <= 0:
            continue
        if quote["change_pct"] > 0:
            up += 1
        elif quote["change_pct"] < 0:
            down += 1
        shares = flows.get(code)
        if shares is not None and info.get("industry") in sums:
            sums[info["industry"]] += shares * quote["close"]
    return up, down, sums


class OfficialFixtureTests(unittest.TestCase):
    def test_bid_and_ask_are_not_a_trade_price(self):
        self.assertEqual(_mis_price({"z": "-", "b": "10.5_1", "a": "10.6_1", "y": "10.4"}), 0.0)
        self.assertEqual(_mis_price({"z": "10.5", "b": "10.4_1", "y": "10.4"}), 10.5)

    def test_otc_fields_are_read_by_name(self):
        fields = _otc_field_index(["代號", "名稱", "收盤 ", "漲跌", "最高 ", "最低", " 成交金額(元)"])
        self.assertEqual(fields["收盤"], 2)
        self.assertEqual(fields["成交金額(元)"], 6)

    def test_fixture_counts_and_sector_sums_match_independent_recomputation(self):
        fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
        up, down, sums = recompute(fixture)
        seed_up = seed_down = 0
        companies = fixture["companies"]
        for row in fixture["listed"]:
            if row["code"] not in companies:
                continue
            if row["change_pct"] > 0:
                seed_up += 1
            elif row["change_pct"] < 0:
                seed_down += 1
        for row in fixture["otc"]:
            if row["code"] not in companies:
                continue
            if row["change"] > 0:
                seed_up += 1
            elif row["change"] < 0:
                seed_down += 1
        self.assertEqual((seed_up, seed_down), (1454, 351))
        self.assertEqual((up, down), (1452, 350))
        expected = {
            "半導體": 220.11,
            "電子零組件": 52.10,
            "通信網路": 16.17,
            "電機機械": 20.69,
            "金融保險": -16.79,
        }
        for name, value in expected.items():
            self.assertAlmostEqual(sums[name] / 1e8, value, places=2)


if __name__ == "__main__":
    unittest.main()
