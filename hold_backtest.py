"""One pre-registered point-in-time test of the US hold rules versus SPY.

Uses filing dates, next-day entry, 1-year and 3-year holds, and 0.10% round-trip cost.
Does not change thresholds after seeing results. Past results do not predict returns.
"""

from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path
from statistics import mean

from hold_rules import evaluate
from hold_screen import choose_universe
from hold_sec import build_metrics, close_on_or_after, fetch_prices, load_facts, load_submissions, next_close

OUT = Path(__file__).resolve().parent / "docs" / "中長期選股回測.json"
COST = 0.001
QUARTERS = []
for year in range(2018, 2026):
    for month, day in ((3, 31), (6, 30), (9, 30), (12, 31)):
        QUARTERS.append(date(year, month, day).isoformat())


def _forward(bars, start_day: str, years: int):
    entry = next_close(bars, start_day)
    if not entry:
        return None
    target = (date.fromisoformat(entry["date"]) + timedelta(days=365 * years)).isoformat()
    exit_bar = close_on_or_after(bars, target)
    if not exit_bar or exit_bar["date"] <= entry["date"]:
        return None
    return exit_bar["close"] / entry["close"] - 1


def run(limit: int = 400) -> dict:
    universe = choose_universe(limit)
    spy = fetch_prices("SPY", "10y")
    prepared = []
    missing_prices = 0
    for row in universe:
        try:
            prices = fetch_prices(row["ticker"], "10y")
            facts = load_facts(row["cik"])
            submissions = load_submissions(row["cik"])
            prepared.append((row, prices, facts, submissions))
        except Exception:
            missing_prices += 1
    horizons = {1: [], 3: []}
    for asof in QUARTERS:
        members = []
        for row, prices, facts, submissions in prepared:
            try:
                metrics = build_metrics(row["ticker"], row["cik"], row["name"], asof, prices, facts, submissions)
                result = evaluate(metrics)
            except Exception:
                continue
            if result["bucket"] == "pass":
                members.append((row["ticker"], prices["bars"]))
        if len(members) < 5:
            continue
        for years, last_asof in ((1, "2025-12-15"), (3, "2023-12-15")):
            if asof > last_asof:
                continue
            rets = []
            for _ticker, bars in members:
                ret = _forward(bars, asof, years)
                if ret is not None:
                    rets.append(ret - COST)
            spy_ret = _forward(spy["bars"], asof, years)
            if rets and spy_ret is not None:
                horizons[years].append({
                    "asof": asof,
                    "n": len(rets),
                    "portfolio": mean(rets),
                    "spy": spy_ret,
                    "excess": mean(rets) - spy_ret,
                })
    summary = {}
    for years, rows in horizons.items():
        if not rows:
            summary[str(years)] = {"n_dates": 0}
            continue
        summary[str(years)] = {
            "n_dates": len(rows),
            "avg_names": round(mean(r["n"] for r in rows), 1),
            "avg_portfolio": round(mean(r["portfolio"] for r in rows), 4),
            "avg_spy": round(mean(r["spy"] for r in rows), 4),
            "avg_excess": round(mean(r["excess"] for r in rows), 4),
            "beat_share": round(sum(1 for r in rows if r["excess"] > 0) / len(rows), 3),
        }
    beat_1y = (summary.get("1") or {}).get("avg_excess")
    beat_3y = (summary.get("3") or {}).get("avg_excess")
    verdict = "這次測試沒有穩定贏過 SPY，頁面只當風險過濾，不當成買進清單。"
    if beat_1y is not None and beat_3y is not None and beat_1y > 0 and beat_3y > 0:
        verdict = "這次樣本裡平均報酬高過 SPY，但仍有倖存者偏差，不能當成會預測報酬。"
    payload = {
        "rule": "符合條件，季底形成，申報日對齊，隔日收盤進場",
        "cost": COST,
        "universe": len(universe),
        "missing_prices": missing_prices,
        "survivorship": "股票池來自目前仍在 SEC 對照表、且今天仍有價格的公司。下市公司大多不在樣本裡，結果會偏樂觀。",
        "benchmark": "SPY 價格報酬，未含完整股息再投資。",
        "horizons": summary,
        "verdict": verdict,
    }
    OUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"horizons": summary, "verdict": verdict, "missing_prices": missing_prices}, ensure_ascii=False))
    return payload


if __name__ == "__main__":
    run()
