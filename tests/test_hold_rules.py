"""Point-in-time filing dates, split-adjusted dilution, missing data, foreign filers."""

from __future__ import annotations

import unittest

from hold_rules import evaluate
from hold_sec import _asof_rows, concept_rows, liquid_funds, revenue_series_inconsistent, select_revenue_rows, split_factor_after, ttm_from_rows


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
            {"start": "2022-01-01", "end": "2022-09-30", "val": 100, "filed": "2022-11-07", "form": "10-Q", "accn": "a"},
            {"start": "2022-01-01", "end": "2022-12-31", "val": 999, "filed": "2023-02-21", "form": "10-K", "accn": "b"},
        ]
        kept = _asof_rows(rows, "2022-12-30")
        self.assertEqual(len(kept), 1)
        self.assertEqual(kept[0]["val"], 100)
        self.assertTrue(all(row["filed"] <= "2022-12-30" for row in kept))

    def test_later_restatement_does_not_rewrite_the_past(self):
        rows = [
            {"start": "2021-01-01", "end": "2021-12-31", "val": 50, "filed": "2022-02-24", "form": "10-K", "accn": "old"},
            {"start": "2021-01-01", "end": "2021-12-31", "val": 80, "filed": "2023-02-21", "form": "10-K", "accn": "new"},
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

    def test_proxy_statement_cannot_override_10k_net_income(self):
        rows = [
            {"start": "2025-01-01", "end": "2025-12-31", "val": 3511400000, "filed": "2026-02-17", "form": "10-K", "accn": "k"},
            {"start": "2025-01-01", "end": "2025-12-31", "val": 3511, "filed": "2026-04-16", "form": "DEF 14A", "accn": "p"},
        ]
        kept = _asof_rows(rows, "2026-12-29")
        self.assertEqual(len(kept), 1)
        self.assertEqual(kept[0]["val"], 3511400000)

    def test_inconsistent_restated_revenue_needs_a_check(self):
        rows = [
            {"start": "2025-01-01", "end": "2025-06-30", "val": 18247000000, "filed": "2026-07-23", "form": "10-Q"},
            {"start": "2025-01-01", "end": "2025-09-30", "val": 14703000000, "filed": "2026-10-22", "form": "10-Q"},
        ]
        self.assertTrue(revenue_series_inconsistent(rows))
        result = evaluate(base_metrics(revenue_ttm=None, revenue_yoy=None, revenue_needs_check=True))
        self.assertEqual(result["bucket"], "nodata")
        self.assertNotEqual(result["bucket"], "pass")

    def test_implausible_share_drop_cannot_pass(self):
        result = evaluate(base_metrics(dilution_1y=None, share_needs_check=True))
        self.assertEqual(result["bucket"], "nodata")
        statuses = {check["id"]: check["status"] for check in result["checks"]}
        self.assertEqual(statuses["dilution_1y"], "nodata")

    def test_liquid_funds_use_same_day_marketable_securities(self):
        facts = {"facts": {"us-gaap": {
            "ShortTermInvestments": {"units": {"USD": [
                {"end": "2026-09-30", "val": 420032000, "filed": "2026-11-05", "form": "10-Q"},
            ]}},
            "LongTermInvestments": {"units": {"USD": [
                {"end": "2026-09-30", "val": 930684000, "filed": "2026-11-05", "form": "10-Q"},
            ]}},
            "Investments": {"units": {"USD": [
                {"end": "2026-09-30", "val": 1582868000, "filed": "2026-11-05", "form": "10-Q"},
            ]}},
        }}}
        funds = liquid_funds(facts, "2026-12-29", 513359000, "2026-09-30")
        self.assertEqual(funds["value"], 513359000 + 420032000 + 930684000)
        stale = {"facts": {"us-gaap": {
            "AvailableForSaleSecuritiesDebtSecuritiesCurrent": {"units": {"USD": [
                {"end": "2025-09-30", "val": 420850000, "filed": "2025-11-10", "form": "10-Q"},
            ]}},
        }}}
        missing = liquid_funds(stale, "2026-12-29", 45799000, "2026-09-30")
        self.assertTrue(missing["needs_check"])
        self.assertIsNone(missing["value"])
        old = {"facts": {"us-gaap": {
            "ShortTermInvestments": {"units": {"USD": [
                {"end": "2024-12-31", "val": 100, "filed": "2025-02-01", "form": "10-K"},
            ]}},
        }}}
        gone = liquid_funds(old, "2026-12-29", 800_000_000, "2026-09-30")
        self.assertFalse(gone["needs_check"])
        self.assertEqual(gone["value"], 800_000_000)

    def test_unmatched_investments_do_not_block_a_cash_only_pass(self):
        debt = evaluate(base_metrics(cash=800_000_000, debt=100_000_000, liquid_needs_check=True, liquid_funds=None))
        debt_check = next(check for check in debt["checks"] if check["id"] == "debt_cash")
        self.assertEqual(debt_check["status"], "pass")
        self.assertIn("只計現金", debt_check["detail"])
        self.assertEqual(debt["bucket"], "pass")
        runway = evaluate(base_metrics(
            ocf_ttm=-10_000_000,
            fcf_ttm=-20_000_000,
            cash=80_000_000,
            liquid_needs_check=True,
            liquid_funds=None,
        ))
        runway_check = next(check for check in runway["checks"] if check["id"] == "runway")
        self.assertEqual(runway_check["status"], "pass")
        short = evaluate(base_metrics(
            cash=10_000_000,
            debt=100_000_000,
            ocf_ttm=5_000_000,
            liquid_needs_check=True,
            liquid_funds=None,
        ))
        short_debt = next(check for check in short["checks"] if check["id"] == "debt_cash")
        self.assertEqual(short_debt["status"], "nodata")

    def test_smr_runway_counts_marketable_investments(self):
        result = evaluate(base_metrics(
            revenue_ttm=2_729_000,
            ocf_ttm=-605_122_000,
            fcf_ttm=-607_536_000,
            net_income_ttm=-186_036_000,
            cash=513_359_000,
            liquid_funds=513_359_000 + 420_032_000 + 930_684_000,
            cash_date="2026-09-30",
        ))
        runway = next(check for check in result["checks"] if check["id"] == "runway")
        self.assertGreater(runway["value"], 2.9)
        self.assertLess(runway["value"], 3.2)
        self.assertIn("流動資金", runway["detail"])
        self.assertNotIn("0.8", runway["detail"])

    def test_rgti_runway_counts_available_for_sale_securities(self):
        funds = 45_799_000 + 337_514_000 + 113_830_000
        result = evaluate(base_metrics(
            revenue_ttm=12_800_000,
            ocf_ttm=-60_000_000,
            fcf_ttm=-110_000_000,
            net_income_ttm=-40_841_000,
            cash=45_799_000,
            liquid_funds=funds,
            cash_date="2026-09-30",
        ))
        runway = next(check for check in result["checks"] if check["id"] == "runway")
        self.assertGreater(runway["value"], 4.0)
        self.assertNotIn("0.4 年", result["sentence"])

    def test_positive_operating_cash_does_not_claim_money_runs_out(self):
        result = evaluate(base_metrics(
            ocf_ttm=168_300_000_000,
            fcf_ttm=-46_890_000_000,
            cash=55_783_000_000,
            liquid_funds=55_783_000_000 + 58_443_000_000,
            net_income_ttm=10_000_000_000,
        ))
        runway = next(check for check in result["checks"] if check["id"] == "runway")
        self.assertEqual(runway["status"], "pass")
        self.assertIn("資本支出很大", runway["detail"])
        self.assertNotIn("還能撐", runway["detail"])
        self.assertNotEqual(result["bucket"], "risk")

    def test_profitable_dilution_is_not_called_unprofitable(self):
        result = evaluate(base_metrics(net_income_ttm=3_000_000_000, dilution_1y=0.19))
        self.assertEqual(result["bucket"], "dilution")
        self.assertIn("仍在獲利", result["sentence"])
        self.assertNotIn("還沒證明", result["sentence"])

    def test_newer_revenue_tag_beats_stale_tag(self):
        facts = {
            "facts": {
                "us-gaap": {
                    "RevenueFromContractWithCustomerIncludingAssessedTax": {
                        "units": {"USD": [{"start": "2023-01-01", "end": "2023-03-31", "val": 1, "filed": "2023-05-11", "form": "10-Q"}]}
                    },
                    "Revenues": {
                        "units": {"USD": [{"start": "2026-01-01", "end": "2026-09-30", "val": 9, "filed": "2026-11-01", "form": "10-Q"}]}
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

    def test_contract_revenue_subset_uses_same_period_total(self):
        facts = {
            "facts": {
                "us-gaap": {
                    "RevenueFromContractWithCustomerExcludingAssessedTax": {
                        "units": {"USD": [
                            {"start": "2025-07-01", "end": "2026-06-30", "val": 9_295_000, "filed": "2026-07-30", "form": "10-Q"},
                            {"start": "2024-07-01", "end": "2025-06-30", "val": 9_696_000, "filed": "2025-07-31", "form": "10-Q"},
                        ]}
                    },
                    "Revenues": {
                        "units": {"USD": [
                            {"start": "2025-07-01", "end": "2026-06-30", "val": 1_926_734_000, "filed": "2026-07-30", "form": "10-Q"},
                            {"start": "2024-07-01", "end": "2025-06-30", "val": 1_800_000_000, "filed": "2025-07-31", "form": "10-Q"},
                        ]}
                    },
                }
            }
        }
        rows, unit = select_revenue_rows(facts, "2026-12-29")
        ttm = ttm_from_rows(rows)
        self.assertEqual(unit, "USD")
        self.assertEqual(ttm["value"], 1_926_734_000)

    def test_small_revenue_tag_gap_keeps_contract_total(self):
        facts = {
            "facts": {
                "us-gaap": {
                    "RevenueFromContractWithCustomerExcludingAssessedTax": {
                        "units": {"USD": [
                            {"start": "2025-01-01", "end": "2025-12-31", "val": 100, "filed": "2026-02-01", "form": "10-K"},
                        ]}
                    },
                    "Revenues": {
                        "units": {"USD": [
                            {"start": "2025-01-01", "end": "2025-12-31", "val": 103, "filed": "2026-02-01", "form": "10-K"},
                        ]}
                    },
                }
            }
        }
        rows, _unit = select_revenue_rows(facts, "2026-12-29")
        self.assertEqual(ttm_from_rows(rows)["value"], 100)

    def test_inconsistent_total_revenue_does_not_replace_contract_tag(self):
        facts = {
            "facts": {
                "us-gaap": {
                    "RevenueFromContractWithCustomerExcludingAssessedTax": {
                        "units": {"USD": [
                            {"start": "2025-01-01", "end": "2025-12-31", "val": 100, "filed": "2026-02-01", "form": "10-K"},
                        ]}
                    },
                    "Revenues": {
                        "units": {"USD": [
                            {"start": "2024-01-01", "end": "2024-09-30", "val": 900, "filed": "2024-11-01", "form": "10-Q"},
                            {"start": "2024-01-01", "end": "2024-12-31", "val": 700, "filed": "2025-02-01", "form": "10-K"},
                            {"start": "2025-01-01", "end": "2025-12-31", "val": 800, "filed": "2026-02-01", "form": "10-K"},
                        ]}
                    },
                }
            }
        }
        rows, _unit = select_revenue_rows(facts, "2026-12-29")
        self.assertEqual(ttm_from_rows(rows)["value"], 100)
