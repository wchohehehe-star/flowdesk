"""Point-in-time filing dates, split-adjusted dilution, missing data, foreign filers."""

from __future__ import annotations

import unittest

from hold_rules import evaluate
from hold_sec import _asof_rows, concept_rows, split_factor_after, ttm_from_rows


def base_metrics(**overrides):
    data = {
        "ticker": "TEST",
        "name": "Test Co",
        "sic": "7372",
        "period": "2025-12-31",
        "revenue_ttm": 2_000_000_000,
        "revenue_yoy": 0.20,
        "ocf_ttm": 400_000_000,
        "fcf_ttm": 300_000_000,
        "net_income_ttm": 200_000_000,
        "net_income_prior": 100_000_000,
        "dilution_1y": 0.01,
        "dilution_3y": 0.04,
        "cash": 800_000_000,
        "debt": 100_000_000,
        "price": 20.0,
        "sma200": 18.0,
        "ps": 8.0,
        "price_date": "2026-12-28",
    }
    data.update(overrides)
    return data


class HoldRuleTests(unittest.TestCase):
    def test_future_filing_is_ignored_on_asof_date(self):
        rows = [
            {"start": "2022-01-01", "end": "2022-09-30", "val": 100, "filed": "2022-11-07", "accn": "a"},
            {"start": "2022-01-01", "end": "2022-12-31", "val": 999, "filed": "2023-02-21", "accn": "b"},
        ]
        kept = _asof_rows(rows, "2022-12-30")
        self.assertEqual(len(kept), 1)
        self.assertEqual(kept[0]["val"], 100)
        self.assertTrue(all(row["filed"] <= "2022-12-30" for row in kept))

    def test_later_restatement_does_not_rewrite_the_past(self):
        rows = [
            {"start": "2021-01-01", "end": "2021-12-31", "val": 50, "filed": "2022-02-24", "accn": "old"},
            {"start": "2021-01-01", "end": "2021-12-31", "val": 80, "filed": "2023-02-21", "accn": "new"},
        ]
        kept = _asof_rows(rows, "2022-12-30")
        self.assertEqual(kept[0]["val"], 50)

    def test_split_adjusted_dilution_ignores_split_jump(self):
        splits = [{"date": "2022-08-01", "numerator": 2, "denominator": 1}]
        before = 100 * split_factor_after(splits, "2022-06-30")
        after = 200 * split_factor_after(splits, "2022-09-30")
        self.assertEqual(before, 200)
        self.assertEqual(after, 200)
        self.assertAlmostEqual(after / before - 1, 0.0)

    def test_missing_data_is_not_a_pass(self):
        result = evaluate(base_metrics(ocf_ttm=None, fcf_ttm=None))
        self.assertEqual(result["bucket"], "nodata")
        statuses = {check["id"]: check["status"] for check in result["checks"]}
        self.assertEqual(statuses["operating_cash"], "nodata")
        self.assertNotEqual(statuses["operating_cash"], "pass")

    def test_foreign_filer_with_stale_facts_is_insufficient(self):
        result = evaluate({
            "ticker": "QNTM",
            "name": "Foreign",
            "foreign": True,
            "insufficient": True,
            "insufficient_reason": "最近營收期間停在 2019-12-31，資料過舊，標成資料不足。",
        })
        self.assertEqual(result["bucket"], "nodata")
        self.assertTrue(all(check["status"] == "nodata" for check in result["checks"]))

    def test_bank_is_not_applicable(self):
        result = evaluate(base_metrics(sic="6021"))
        self.assertEqual(result["bucket"], "na")

    def test_tiny_revenue_and_dilutive_losses_are_high_risk(self):
        result = evaluate(base_metrics(
            revenue_ttm=10_000_000,
            revenue_yoy=-0.2,
            ocf_ttm=-20_000_000,
            fcf_ttm=-25_000_000,
            net_income_ttm=-30_000_000,
            net_income_prior=-10_000_000,
            dilution_1y=0.25,
            cash=20_000_000,
            debt=0,
        ))
        self.assertEqual(result["bucket"], "risk")
        self.assertIn("營收", result["sentence"])

    def test_all_clear_company_passes(self):
        result = evaluate(base_metrics())
        self.assertEqual(result["bucket"], "pass")

    def test_newer_revenue_tag_beats_stale_tag(self):
        facts = {
            "facts": {
                "us-gaap": {
                    "RevenueFromContractWithCustomerIncludingAssessedTax": {
                        "units": {"USD": [{"start": "2023-01-01", "end": "2023-03-31", "val": 1, "filed": "2023-05-11"}]}
                    },
                    "Revenues": {
                        "units": {"USD": [{"start": "2026-01-01", "end": "2026-09-30", "val": 9, "filed": "2026-11-01"}]}
                    },
                }
            }
        }
        rows, unit = concept_rows(
            facts,
            (
                ("us-gaap", "RevenueFromContractWithCustomerIncludingAssessedTax"),
                ("us-gaap", "Revenues"),
            ),
            "2026-12-29",
        )
        self.assertEqual(unit, "USD")
        self.assertEqual(rows[0]["end"], "2026-09-30")
