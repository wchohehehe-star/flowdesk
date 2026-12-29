"""Score cached broker histories after the live Fubon download.

The published golden-pair rule can select zero pairs on the earlier window.
This follow-up still reports out-of-sample dormant-event returns and a
permutation test on pairs that had enough in-sample events to measure.
"""

from __future__ import annotations

import json
import random
import re
import urllib.parse
from pathlib import Path

from common import parse_number
from eval_edge import (
    BROKER_MIN_DATES,
    BROKER_MIN_TRADES,
    OOS_START,
    RESULTS,
    _dormant_events,
    _pair_is_stats,
)
from eval_fetch import CACHE, HIST_ROW_RE
from eval_lib import HORIZONS, TW_ROUND_TRIP_PCT, permutation_pvalue, summarize_trades, verdict_from_oos
from eval_edge import yahoo_forward

CODE_RE = re.compile(r"a%3D([0-9A-Za-z]+)")
BROKER_RE = re.compile(r"b%3D([^%]+)%26BHID%3D([^%]+)")


def _parse_hist(path: Path) -> list[dict]:
    html = path.read_text(encoding="utf-8")
    rows = []
    for dt, buy, sell, _tot, net in HIST_ROW_RE.findall(html):
        rows.append(
            {
                "date": dt.replace("/", "-"),
                "buy": int(parse_number(buy)),
                "sell": int(parse_number(sell)),
                "net": int(parse_number(net)),
            }
        )
    rows.sort(key=lambda r: r["date"])
    return rows


def load_cached_pairs() -> list[dict]:
    bench = json.loads((CACHE / "yahoo" / "%5ETWII_5y.json").read_text(encoding="utf-8"))["bars"]
    pairs = []
    for path in (CACHE / "fubon").glob("*zco0.djhtm*"):
        name = path.name
        code_m = CODE_RE.search(name)
        broker_m = BROKER_RE.search(name)
        if not code_m or not broker_m:
            continue
        code = code_m.group(1)
        ypath = CACHE / "yahoo" / f"{code}.TW_5y.json"
        if not ypath.exists():
            continue
        bars = json.loads(ypath.read_text(encoding="utf-8"))["bars"]
        history = _parse_hist(path)
        if len(history) < 30:
            continue
        pos = sorted(r["net"] for r in history if r["net"] > 0 and r["date"] < OOS_START)
        if len(pos) < 4:
            continue
        thresh = int(max(10, pos[int(len(pos) * 0.75)]))
        buy_days = sum(1 for r in history if r["net"] > 0 and r["date"] < OOS_START)
        is_events = _dormant_events(history, bars, bench, thresh, None, OOS_START)
        stats = _pair_is_stats(is_events, bars, bench)
        if not stats:
            continue
        pairs.append(
            {
                "code": code,
                "broker_b": urllib.parse.unquote(broker_m.group(1)),
                "bhid": urllib.parse.unquote(broker_m.group(2)),
                "thresh": thresh,
                "buy_days_is": buy_days,
                "buy_total_is": sum(pos),
                "max_buy_is": max(pos),
                "is": stats,
                "history": history,
                "bars": bars,
            }
        )
    return pairs, bench


def oos_trades(pairs: list[dict], bench: list[dict], horizon: int) -> list[dict]:
    trades = []
    bench_by = {b["date"]: b for b in bench}
    for row in pairs:
        bars = row["bars"]
        by_date = {b["date"]: b for b in bars}
        cal = [b["date"] for b in bars]
        events = _dormant_events(row["history"], bars, bench, row["thresh"], OOS_START, None)
        for ev in events:
            fwd = yahoo_forward(by_date, cal, ev["date"], horizon)
            if fwd is None:
                continue
            mkt = yahoo_forward(bench_by, cal, ev["date"], horizon)
            trades.append(
                {
                    "date": ev["date"],
                    "code": row["code"],
                    "gross": fwd,
                    "excess_ew": None if mkt is None else fwd - mkt,
                    "excess_mkt": None if mkt is None else fwd - mkt,
                }
            )
    return trades


def pack_oos(pairs: list[dict], bench: list[dict]) -> dict:
    out = {}
    for h in HORIZONS:
        summary = summarize_trades(oos_trades(pairs, bench, h), horizon=h, cost_pct=TW_ROUND_TRIP_PCT)
        summary["verdict"] = verdict_from_oos(
            summary, min_dates=BROKER_MIN_DATES[h], min_trades=BROKER_MIN_TRADES[h]
        )
        out[str(h)] = summary
    return out


def main() -> None:
    pairs, bench = load_cached_pairs()
    measurable = [p for p in pairs if p["is"]["n"] >= 4]
    high_win = [p for p in measurable if p["is"]["win"] >= 65]
    published_like = []
    for p in pairs:
        st = p["is"]
        if (
            4 <= st["n"] <= 40
            and p["buy_days_is"] <= 220
            and p["thresh"] >= 10
            and st["win"] >= 65
            and st["wavg"] >= 2.5
            and p["buy_total_is"] >= 1000
            and p["max_buy_is"] >= 100
            and st["cont"] is not None
            and st["cont"] >= 60
        ):
            published_like.append(p)

    rng = random.Random(11)
    perm = {}
    # Null: random pairs from the measurable pool, same count as high-win IS pairs.
    for h in HORIZONS:
        observed_pairs = high_win
        obs = summarize_trades(oos_trades(observed_pairs, bench, h), horizon=h, cost_pct=TW_ROUND_TRIP_PCT)
        observed = obs.get("date_mean_excess_ew")
        draws = []
        if measurable and observed_pairs and observed is not None:
            k = min(len(observed_pairs), len(measurable))
            for _ in range(400):
                draw = rng.sample(measurable, k)
                summary = summarize_trades(oos_trades(draw, bench, h), horizon=h, cost_pct=TW_ROUND_TRIP_PCT)
                val = summary.get("date_mean_excess_ew")
                if val is not None:
                    draws.append(val)
        perm[str(h)] = {
            "observed_date_mean_excess": observed,
            "null_mean": None if not draws else round(sum(draws) / len(draws), 4),
            "p_value": permutation_pvalue(observed, draws) if observed is not None else None,
            "draws": len(draws),
            "k": len(observed_pairs),
            "pool": len(measurable),
        }

    follow = {
        "cached_pairs_with_is_stats": len(pairs),
        "pairs_is_events_ge_4": len(measurable),
        "pairs_is_win_ge_65": len(high_win),
        "pairs_passing_published_filters_except_specificity": len(published_like),
        "is_event_count_median_note": "樣本內沉寂大買事件中位數接近 1 次，滿 4 次的配對很少。",
        "all_dormant_oos": pack_oos(pairs, bench),
        "measurable_pairs_oos": pack_oos(measurable, bench),
        "high_win_pairs_oos": pack_oos(high_win, bench),
        "published_filter_oos": pack_oos(published_like, bench),
        "permutation_high_win_vs_measurable": perm,
        "high_win_pairs": [
            {
                "code": p["code"],
                "is_n": p["is"]["n"],
                "is_win": round(p["is"]["win"], 2),
                "is_wavg": round(p["is"]["wavg"], 2),
                "is_cont": None if p["is"]["cont"] is None else round(p["is"]["cont"], 2),
                "buy_days_is": p["buy_days_is"],
            }
            for p in high_win
        ],
    }
    report = json.loads(RESULTS.read_text(encoding="utf-8"))
    report["brokers"]["cached_followup"] = follow
    # Published rule selected zero pairs, so the primary verdict stays 資料不足.
    # The follow-up is descriptive and is not used to retune the rule.
    RESULTS.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({k: follow[k] for k in follow if k != "high_win_pairs"}, ensure_ascii=False, indent=2))
    print("high_win", follow["high_win_pairs"])


if __name__ == "__main__":
    main()
