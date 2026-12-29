"""Honest out-of-sample evaluation of flowdesk selection signals.

Run from the repo root:
    python3 eval_edge.py

Caches public downloads under .cache/eval/. Writes results/signal_eval.json.
Research only. Missing sources are reported as gaps, never filled in.
"""

from __future__ import annotations

import argparse
import json
import math
import random
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path
from statistics import mean, median

from eval_fetch import (
    CACHE,
    SourceBlocked,
    fetch_broker_history,
    fetch_top_brokers,
    load_companies,
    load_themes,
    load_tw_panel,
    retry_missing_inst,
    yahoo_chart,
)
from eval_lib import (
    HORIZONS,
    TW_ROUND_TRIP_PCT,
    US_ROUND_TRIP_PCT,
    chronological_split,
    forward_from_next_open,
    permutation_pvalue,
    summarize_trades,
    verdict_from_oos,
)
from tw_data import EXCLUDED_INDUSTRIES
from us_sectors import FINE, INFLOW_CMF, SECTORS, is_us_pick, us_signal, window_stats

ROOT = Path(__file__).resolve().parent
RESULTS = ROOT / "results" / "signal_eval.json"
TW_START = date(2022, 1, 3)
OOS_START = "2025-01-01"
BROKER_HIST_START = date(2021, 12, 1)
MIN_DATES = {5: 40, 20: 25}
MIN_TRADES = {5: 80, 20: 50}
BROKER_MIN_DATES = {5: 20, 20: 15}
BROKER_MIN_TRADES = {5: 25, 20: 20}


def log(msg: str) -> None:
    print(msg, flush=True)


def _pressure(high, low, close) -> float:
    span = high - low
    if span <= 0:
        return 0.0
    return ((close - low) - (high - close)) / span * 100.0


def build_tw_book(panel: list[dict]) -> dict:
    calendar = [entry["date"] for entry in panel]
    index = {day: i for i, day in enumerate(calendar)}
    series: dict[str, list[dict | None]] = defaultdict(lambda: [None] * len(panel))
    last_adj: dict[str, float] = {}
    last_close: dict[str, float] = {}
    for i, entry in enumerate(panel):
        for code, row in entry["rows"].items():
            close = row["close"]
            chg = row["chg"]
            if code in last_adj and last_close.get(code):
                adj_close = last_adj[code] * (1 + chg / 100.0) if chg > -100 else close
            else:
                adj_close = close
            factor = adj_close / close if close else 1.0
            last_adj[code] = adj_close
            last_close[code] = close
            series[code][i] = {
                "date": entry["date"],
                "open": row["open"] * factor if row["open"] else None,
                "high": row["high"] * factor if row["high"] else None,
                "low": row["low"] * factor if row["low"] else None,
                "close": adj_close,
                "raw_close": close,
                "chg": chg,
                "value": row["value"],
                "shares": row["shares"],
            }
    return {"calendar": calendar, "index": index, "series": series, "panel": panel}


def tw_forward(book: dict, code: str, signal_i: int, horizon: int) -> float | None:
    bars = book["series"].get(code)
    if not bars:
        return None
    # Require the stock to trade on the signal day, the next session, and the exit session.
    entry_i = signal_i + 1
    exit_i = signal_i + horizon
    if exit_i >= len(bars) or entry_i >= len(bars):
        return None
    signal_bar = bars[signal_i]
    entry_bar = bars[entry_i]
    exit_bar = bars[exit_i]
    if signal_bar is None or entry_bar is None or exit_bar is None:
        return None
    entry = entry_bar.get("open")
    exit_price = exit_bar.get("close")
    if entry is None or exit_price is None or entry <= 0 or exit_price <= 0:
        return None
    return (exit_price / entry - 1.0) * 100.0


def yahoo_forward(bars_by_date: dict[str, dict], calendar: list[str], signal_date: str, horizon: int) -> float | None:
    if signal_date not in bars_by_date:
        return None
    try:
        i = calendar.index(signal_date)
    except ValueError:
        return None
    window = []
    for j in range(i, i + horizon + 1):
        if j >= len(calendar):
            return None
        bar = bars_by_date.get(calendar[j])
        if not bar:
            window.append({"open": None, "close": None})
        else:
            window.append(bar)
    return forward_from_next_open(window, 0, horizon)


def universe_forwards(book: dict, min_value: float) -> dict[tuple[int, int], float]:
    out = {}
    n = len(book["calendar"])
    for i in range(n):
        for h in HORIZONS:
            vals = []
            entry = book["panel"][i]
            for code, row in entry["rows"].items():
                if row["value"] < min_value:
                    continue
                fwd = tw_forward(book, code, i, h)
                if fwd is not None:
                    vals.append(fwd)
            if vals:
                out[(i, h)] = mean(vals)
    return out


def attach_excess(trade: dict, universe: dict, market: dict, signal_i: int, horizon: int) -> None:
    uni = universe.get((signal_i, horizon))
    mkt = market.get((signal_i, horizon))
    trade["excess_ew"] = None if uni is None else trade["gross"] - uni
    trade["excess_mkt"] = None if mkt is None else trade["gross"] - mkt


def split_trades(trades: list[dict]) -> dict[str, list[dict]]:
    return {
        "in_sample": [t for t in trades if t["date"] < OOS_START],
        "out_of_sample": [t for t in trades if t["date"] >= OOS_START],
        "full": trades,
    }


def pack_signal(name: str, trades_by_h: dict[int, list[dict]], cost: float, notes: list[str], min_dates=None, min_trades=None) -> dict:
    min_dates = min_dates or MIN_DATES
    min_trades = min_trades or MIN_TRADES
    packed = {"name": name, "notes": notes, "horizons": {}}
    oos_verdicts = []
    for h in HORIZONS:
        trades = trades_by_h.get(h) or []
        parts = split_trades(trades)
        horizon_pack = {}
        for label, subset in parts.items():
            horizon_pack[label] = summarize_trades(subset, horizon=h, cost_pct=cost)
        oos = horizon_pack["out_of_sample"]
        verdict = verdict_from_oos(oos, min_dates=min_dates[h], min_trades=min_trades[h])
        horizon_pack["verdict"] = verdict
        packed["horizons"][str(h)] = horizon_pack
        oos_verdicts.append(verdict)
    if all(v == "資料不足" for v in oos_verdicts):
        packed["oos_rule_verdict"] = "資料不足"
    elif all(v == "有效" for v in oos_verdicts):
        packed["oos_rule_verdict"] = "有效"
    else:
        packed["oos_rule_verdict"] = "看不出優勢"
    # Robust label: OOS excess must clear the pre-registered rule, and the earlier
    # in-sample window must at least have a positive mean excess. A result that
    # appears only after 2025 is treated as 看不出優勢.
    robust = packed["oos_rule_verdict"]
    if robust == "有效":
        for h in HORIZONS:
            ins = packed["horizons"][str(h)]["in_sample"]
            if (ins.get("date_mean_excess_ew") or 0) <= 0:
                robust = "看不出優勢"
                break
    packed["verdict"] = robust
    return packed


def tw_market_forwards(calendar: list[str]) -> dict[tuple[int, int], float]:
    chart = yahoo_chart("^TWII", "5y")
    if not chart:
        return {}
    by_date = {b["date"]: b for b in chart["bars"]}
    # Yahoo TWII sometimes lacks a usable open; fall back to prior close only if open missing.
    out = {}
    for i, day in enumerate(calendar):
        for h in HORIZONS:
            fwd = yahoo_forward(by_date, calendar, day, h)
            if fwd is not None:
                out[(i, h)] = fwd
    return out


def sector_tables(book: dict, membership: dict[str, list[str]]) -> tuple[list[dict], list[dict]]:
    shares = []
    changes = []
    for entry in book["panel"]:
        totals = defaultdict(float)
        weighted = defaultdict(float)
        total = 0.0
        for code, row in entry["rows"].items():
            groups = membership.get(code) or []
            if not groups:
                continue
            total += row["value"]
            for g in groups:
                totals[g] += row["value"]
                weighted[g] += row["value"] * row["chg"]
        shares.append({k: v / total * 100 for k, v in totals.items()} if total else {})
        changes.append({k: weighted[k] / totals[k] for k in totals if totals[k]})
    return shares, changes


def evaluate_tw(book: dict, companies: dict, themes: dict) -> dict:
    log("[TW] 計算宇宙與大盤遠期報酬…")
    universe = universe_forwards(book, 50_000_000)
    market = tw_market_forwards(book["calendar"])
    industry_map = {}
    for code, info in companies.items():
        if info["industry"] in EXCLUDED_INDUSTRIES:
            continue
        industry_map[code] = [info["industry"]]
    theme_map = defaultdict(list)
    for theme in themes.get("themes") or []:
        for code in theme.get("members") or {}:
            theme_map[code].append(theme["name"])

    ind_share, ind_chg = sector_tables(book, industry_map)
    theme_share, theme_chg = sector_tables(book, theme_map)

    signals = {
        "tw_industry_inflow_sector": {h: [] for h in HORIZONS},
        "tw_industry_inflow_picks": {h: [] for h in HORIZONS},
        "tw_theme_inflow_sector": {h: [] for h in HORIZONS},
        "tw_theme_inflow_picks": {h: [] for h in HORIZONS},
        "tw_inst_suitable": {h: [] for h in HORIZONS},
        "tw_inst_top10_value": {h: [] for h in HORIZONS},
        "tw_inst_top40_value": {h: [] for h in HORIZONS},
        "tw_inst_rank_rest": {h: [] for h in HORIZONS},
        "tw_foreign_buy": {h: [] for h in HORIZONS},
        "tw_trust_buy": {h: [] for h in HORIZONS},
        "tw_foreign_and_trust": {h: [] for h in HORIZONS},
        "tw_inst_streak3": {h: [] for h in HORIZONS},
        "tw_control_liquid_up": {h: [] for h in HORIZONS},
    }

    n = len(book["calendar"])
    for i in range(1, n):
        entry = book["panel"][i]
        prev = book["panel"][i - 1]
        inst = entry.get("inst") or {}

        def add_stock(bucket, code, extra=None):
            for h in HORIZONS:
                fwd = tw_forward(book, code, i, h)
                if fwd is None:
                    continue
                trade = {"date": entry["date"], "code": code, "gross": fwd}
                if extra:
                    trade.update(extra)
                attach_excess(trade, universe, market, i, h)
                signals[bucket][h].append(trade)

        # Institutional lists
        suitable = []
        for code, row in entry["rows"].items():
            flow = inst.get(code)
            if not flow:
                continue
            if row["value"] < 100_000_000:
                continue
            if not (0 < row["chg"] < 9.5):
                continue
            add_stock("tw_control_liquid_up", code)
            if flow["inst"] > 0 and (flow["foreign"] > 0 or flow["trust"] > 0):
                inst_value = flow["inst"] * row["close"]
                suitable.append((code, inst_value, flow, row))
        suitable.sort(key=lambda x: x[1], reverse=True)
        ranked_codes = {code for code, *_ in suitable[:40]}
        top10 = {code for code, *_ in suitable[:10]}

        for code, inst_value, flow, row in suitable:
            add_stock("tw_inst_suitable", code, {"inst_value": inst_value})
            if code in top10:
                add_stock("tw_inst_top10_value", code, {"inst_value": inst_value})
            if code in ranked_codes:
                add_stock("tw_inst_top40_value", code, {"inst_value": inst_value})
            else:
                add_stock("tw_inst_rank_rest", code, {"inst_value": inst_value})
            if flow["foreign"] > 0:
                add_stock("tw_foreign_buy", code)
            if flow["trust"] > 0:
                add_stock("tw_trust_buy", code)
            if flow["foreign"] > 0 and flow["trust"] > 0:
                add_stock("tw_foreign_and_trust", code)

        # 3-day institutional buy streak, matching the site's streak list (value filter only).
        for code, row in entry["rows"].items():
            if row["value"] < 100_000_000:
                continue
            streak = 0
            for k in range(i, max(-1, i - 5), -1):
                flow_k = (book["panel"][k].get("inst") or {}).get(code)
                if flow_k and flow_k["inst"] > 0:
                    streak += 1
                else:
                    break
            if streak >= 3:
                add_stock("tw_inst_streak3", code, {"streak": streak})

        def eval_groups(share, chg, membership, sector_bucket, pick_bucket):
            inflow = []
            for name, now in share[i].items():
                delta = now - share[i - 1].get(name, 0)
                if delta >= 0.2 and chg[i].get(name, 0) > 0:
                    inflow.append(name)
            members = defaultdict(list)
            for code, groups in membership.items():
                for g in groups:
                    if g in inflow:
                        members[g].append(code)
            for name in inflow:
                # Sector basket: equal-weight members that traded today.
                for h in HORIZONS:
                    fwds = []
                    for code in members[name]:
                        if code not in entry["rows"]:
                            continue
                        fwd = tw_forward(book, code, i, h)
                        if fwd is not None:
                            fwds.append(fwd)
                    if not fwds:
                        continue
                    trade = {"date": entry["date"], "code": name, "gross": mean(fwds)}
                    attach_excess(trade, universe, market, i, h)
                    signals[sector_bucket][h].append(trade)
                for code in members[name]:
                    row = entry["rows"].get(code)
                    prev_row = prev["rows"].get(code)
                    bar = book["series"][code][i]
                    if not row or not bar:
                        continue
                    rvol = (row["value"] / prev_row["value"]) if prev_row and prev_row["value"] else None
                    pressure = _pressure(row["high"], row["low"], row["close"])
                    flow = inst.get(code)
                    inst_value = None if not flow else flow["inst"] * row["close"]
                    if not (0.5 <= row["chg"] < 8.5):
                        continue
                    if row["value"] < 50_000_000:
                        continue
                    if pressure < 20:
                        continue
                    if rvol is not None and rvol < 1.0:
                        continue
                    if inst_value is not None and inst_value < 0:
                        continue
                    add_stock(pick_bucket, code, {"sector": name})

        eval_groups(ind_share, ind_chg, industry_map, "tw_industry_inflow_sector", "tw_industry_inflow_picks")
        eval_groups(theme_share, theme_chg, theme_map, "tw_theme_inflow_sector", "tw_theme_inflow_picks")

        if i % 80 == 0:
            log(f"[TW] 訊號掃描 {entry['date']} ({i}/{n - 1})")

    notes_common = [
        "上市普通股；櫃買中心歷史日成交在本次讀取逾時或中斷，未併入。",
        "產業與主題成員使用目前分類套回歷史，有成員前視偏誤。",
        "族群訊號用收盤後官方日資料近似，無法重現盤中未完成的成交比重與量能。",
        "法人資料以收盤後 T86 為準，最早在下一交易日開盤進場。",
        "報酬用漲跌價差串成的還原因子調整開收盤，近似含息，不是官方還原權值。",
        "只保留目前仍能對上代號的上市資料，下市股票不在樣本內。",
    ]
    packed = {}
    labels = {
        "tw_industry_inflow_sector": "台股官方產業資金移入（族群等權）",
        "tw_industry_inflow_picks": "台股官方產業移入後的個股候選",
        "tw_theme_inflow_sector": "台股主題資金移入（族群等權，目前主題成員）",
        "tw_theme_inflow_picks": "台股主題移入後的個股候選",
        "tw_inst_suitable": "台股法人觀察名單（全部符合條件）",
        "tw_inst_top10_value": "台股法人觀察名單依買超金額前 10",
        "tw_inst_top40_value": "台股法人觀察名單依買超金額前 40（網站列出上限）",
        "tw_inst_rank_rest": "台股法人觀察名單第 41 名之後",
        "tw_foreign_buy": "台股法人名單中的外資買超",
        "tw_trust_buy": "台股法人名單中的投信買超",
        "tw_foreign_and_trust": "台股外資與投信同買",
        "tw_inst_streak3": "台股三大法人連買至少 3 日",
        "tw_control_liquid_up": "對照：上市、成交>=1億、上漲但未近漲停（不看法人）",
    }
    for key, label in labels.items():
        packed[key] = pack_signal(label, signals[key], TW_ROUND_TRIP_PCT, notes_common)
        packed[key]["id"] = key
    packed["_coverage"] = {
        "universe_days_h5": sum(1 for (i, h) in universe if h == 5),
        "market_days_h5": sum(1 for (i, h) in market if h == 5),
        "theme_as_of": themes.get("as_of"),
        "n_themes": len(themes.get("themes") or []),
        "n_companies": len(companies),
    }
    return packed


def _us_tuple_bars(bars: list[dict]) -> list[tuple]:
    out = []
    for b in bars:
        out.append((b["date"], b["high"], b["low"], b["close"], b["volume"]))
    return out


def evaluate_us() -> dict:
    groups = SECTORS + FINE
    symbols = ["SPY"]
    etfs = []
    holdings = []
    for etf, _label, names in groups:
        if etf not in symbols:
            symbols.append(etf)
            etfs.append(etf)
        for s in names:
            if s not in symbols:
                symbols.append(s)
            if s not in holdings:
                holdings.append(s)
    log(f"[US] 抓 {len(symbols)} 檔 Yahoo 日線…")
    data = {}
    failed = []
    blocked = None
    for i, symbol in enumerate(symbols, 1):
        try:
            chart = yahoo_chart(symbol, "5y")
        except SourceBlocked as exc:
            blocked = str(exc)
            failed.append(symbol)
            break
        if chart and chart.get("bars"):
            data[symbol] = chart["bars"]
        else:
            failed.append(symbol)
        if i % 25 == 0:
            log(f"[US] {i}/{len(symbols)}")
    if "SPY" not in data:
        return {
            "blocked": blocked,
            "failed": failed,
            "verdict": "資料不足",
            "notes": ["讀不到 SPY，美股訊號無法評估。"],
        }

    spy_dates = [b["date"] for b in data["SPY"]]
    spy_by_date = {b["date"]: b for b in data["SPY"]}
    by_symbol_date = {s: {b["date"]: b for b in bars} for s, bars in data.items()}

    def us_fwd(symbol, day, h):
        return yahoo_forward(by_symbol_date.get(symbol) or {}, spy_dates, day, h)

    universe = {}
    market = {}
    for i, day in enumerate(spy_dates):
        for h in HORIZONS:
            m = yahoo_forward(spy_by_date, spy_dates, day, h)
            if m is not None:
                market[(i, h)] = m
            vals = []
            for s in holdings:
                fwd = us_fwd(s, day, h)
                if fwd is not None:
                    vals.append(fwd)
            if vals:
                universe[(i, h)] = mean(vals)

    signals = {
        "us_sector_inflow": {h: [] for h in HORIZONS},
        "us_fine_inflow": {h: [] for h in HORIZONS},
        "us_stock_picks": {h: [] for h in HORIZONS},
        "us_stock_picks_in_inflow_sector": {h: [] for h in HORIZONS},
    }

    spy_index = {d: i for i, d in enumerate(spy_dates)}
    # Precompute ETF and stock metrics by date using only history through that date.
    etf_signal = {}
    for etf, _label, _names in groups:
        bars = data.get(etf)
        if not bars:
            continue
        tuples = _us_tuple_bars(bars)
        date_to_i = {b["date"]: i for i, b in enumerate(bars)}
        for i, bar in enumerate(bars):
            stats5 = window_stats(tuples[: i + 1], 5)
            if not stats5:
                continue
            row = {"cmf5": stats5["cmf"], "ret5": stats5["ret"]}
            etf_signal[(etf, bar["date"])] = us_signal(row)

    stock_pick = {}
    for symbol in holdings:
        bars = data.get(symbol)
        if not bars:
            continue
        tuples = _us_tuple_bars(bars)
        for i, bar in enumerate(bars):
            if i < 21:
                continue
            stats5 = window_stats(tuples[: i + 1], 5)
            stats20 = window_stats(tuples[: i + 1], 20)
            if not stats5 or not stats20:
                continue
            spy_i = spy_index.get(bar["date"])
            if spy_i is None or spy_i < 20:
                continue
            spy_ret20 = (data["SPY"][spy_i]["close"] / data["SPY"][spy_i - 20]["close"] - 1) * 100
            prior = [b["volume"] for b in bars[i - 20 : i]]
            avg = sum(prior) / len(prior) if prior else 0
            rvol = bar["volume"] / avg if avg else 0
            row = {
                "cmf5": stats5["cmf"],
                "ret5": stats5["ret"],
                "rs20": stats20["ret"] - spy_ret20,
                "rvol": rvol,
            }
            stock_pick[(symbol, bar["date"])] = is_us_pick(row)

    holdings_of = {}
    for etf, _label, names in groups:
        holdings_of[etf] = names

    for day in spy_dates:
        i = spy_index[day]
        inflow_broad = [etf for etf, _, _ in SECTORS if etf_signal.get((etf, day)) == "inflow"]
        inflow_fine = [etf for etf, _, _ in FINE if etf_signal.get((etf, day)) == "inflow"]
        for etf in inflow_broad:
            for h in HORIZONS:
                fwd = us_fwd(etf, day, h)
                if fwd is None:
                    continue
                trade = {"date": day, "code": etf, "gross": fwd}
                attach_excess(trade, universe, market, i, h)
                signals["us_sector_inflow"][h].append(trade)
        for etf in inflow_fine:
            for h in HORIZONS:
                fwd = us_fwd(etf, day, h)
                if fwd is None:
                    continue
                trade = {"date": day, "code": etf, "gross": fwd}
                attach_excess(trade, universe, market, i, h)
                signals["us_fine_inflow"][h].append(trade)

        seen_pick = set()
        seen_inflow_pick = set()
        inflow_names = set()
        for etf in inflow_broad + inflow_fine:
            inflow_names.update(holdings_of.get(etf) or [])
        for symbol in holdings:
            if not stock_pick.get((symbol, day)):
                continue
            if symbol not in seen_pick:
                seen_pick.add(symbol)
                for h in HORIZONS:
                    fwd = us_fwd(symbol, day, h)
                    if fwd is None:
                        continue
                    trade = {"date": day, "code": symbol, "gross": fwd}
                    attach_excess(trade, universe, market, i, h)
                    signals["us_stock_picks"][h].append(trade)
            if symbol in inflow_names and symbol not in seen_inflow_pick:
                seen_inflow_pick.add(symbol)
                for h in HORIZONS:
                    fwd = us_fwd(symbol, day, h)
                    if fwd is None:
                        continue
                    trade = {"date": day, "code": symbol, "gross": fwd}
                    attach_excess(trade, universe, market, i, h)
                    signals["us_stock_picks_in_inflow_sector"][h].append(trade)

    notes = [
        "美股用 Yahoo 還原收盤，開盤價按同一因子調整，含分割與股息調整。",
        "成分股是網站手選的目前主要持股，不是歷史完整成分，有存活者與目前名單偏誤。",
        "訊號用日線收盤計算，下一交易日開盤進場。盤中規則無法用日線重現。",
        f"來回成本假設 {US_ROUND_TRIP_PCT:.2f}%（佣金 0，買賣各約 5bp 價差/滑價）。",
        f"讀不到的代號：{', '.join(failed) if failed else '無'}。",
    ]
    packed = {"failed_symbols": failed, "blocked": blocked, "n_symbols": len(data), "spy_start": spy_dates[0], "spy_end": spy_dates[-1]}
    labels = {
        "us_sector_inflow": "美股大類產業資金移入（買產業 ETF）",
        "us_fine_inflow": "美股細分產業資金移入（買產業 ETF）",
        "us_stock_picks": "美股個股候選（不限族群是否移入）",
        "us_stock_picks_in_inflow_sector": "美股移入族群內的個股候選",
    }
    for key, label in labels.items():
        packed[key] = pack_signal(label, signals[key], US_ROUND_TRIP_PCT, notes)
        packed[key]["id"] = key
    return packed


def _dormant_events(history: list[dict], bars: list[dict], bench: list[dict], thresh: int, start: str | None, end: str | None):
    idx = {b["date"].replace("/", "-"): i for i, b in enumerate(bars)}
    # Yahoo dates are ISO; Fubon ISO already converted.
    bench_idx = {b["date"]: i for i, b in enumerate(bench)}
    events = []
    last_buy_i = None
    for row in history:
        day = row["date"]
        i = idx.get(day)
        if i is None:
            continue
        if row["net"] > 0:
            gap = i if last_buy_i is None else i - last_buy_i - 1
            in_window = (start is None or day >= start) and (end is None or day < end)
            if row["net"] >= thresh and gap >= 15 and in_window:
                events.append({"date": day, "index": i, "net": row["net"], "gap": gap})
            last_buy_i = i
    return events


def _pair_is_stats(events, bars, bench):
    idx_ok = []
    ex3 = []
    both = []
    bench_by = {b["date"]: b for b in bench}
    calendar = [b["date"] for b in bars]
    by_date = {b["date"]: b for b in bars}
    for ev in events:
        day = ev["date"]
        ret3 = yahoo_forward(by_date, calendar, day, 3)
        b3 = yahoo_forward(bench_by, calendar, day, 3)
        if ret3 is None or b3 is None:
            continue
        ex = ret3 - b3
        ex3.append(ex)
        ret20 = yahoo_forward(by_date, calendar, day, 20)
        b20 = yahoo_forward(bench_by, calendar, day, 20)
        both.append((ex, None if ret20 is None or b20 is None else ret20 - b20))
        idx_ok.append(ev)
    n = len(ex3)
    if n == 0:
        return None
    win = sum(1 for x in ex3 if x > 0) / n * 100
    # weighted avg by net
    nets = [events[i]["net"] for i in range(len(events))]
    # recompute with aligned events
    aligned_nets = []
    aligned_ex = []
    for ev in events:
        day = ev["date"]
        ret3 = yahoo_forward(by_date, calendar, day, 3)
        b3 = yahoo_forward(bench_by, calendar, day, 3)
        if ret3 is None or b3 is None:
            continue
        aligned_nets.append(ev["net"])
        aligned_ex.append(ret3 - b3)
    total_w = sum(aligned_nets)
    wavg = sum(n_ * e for n_, e in zip(aligned_nets, aligned_ex)) / total_w if total_w else 0
    given = [e20 for e3, e20 in both if e3 > 0 and e20 is not None]
    cont = (sum(1 for e20 in given if e20 > 0) / len(given) * 100) if given else None
    return {
        "n": n,
        "win": win,
        "wavg": wavg,
        "cont": cont,
        "events": idx_ok,
    }


def evaluate_brokers(book: dict, companies: dict, max_stocks: int, broker_limit: int) -> dict:
    calendar = book["calendar"]
    # Universe sized on in-sample median trade value only.
    values = defaultdict(list)
    for entry in book["panel"]:
        if entry["date"] >= OOS_START:
            continue
        for code, row in entry["rows"].items():
            values[code].append(row["value"])
    universe = []
    for code, vals in values.items():
        if len(vals) < 60:
            continue
        med = median(vals)
        if 50_000_000 <= med <= 2_000_000_000:
            universe.append((med, code))
    universe.sort(reverse=True)
    # Spread the sample across the liquidity band rather than only the largest names.
    codes = [c for _m, c in universe]
    if max_stocks and len(codes) > max_stocks:
        step = len(codes) / max_stocks
        picked = [codes[int(i * step)] for i in range(max_stocks)]
        codes = list(dict.fromkeys(picked))
    log(f"[BRK] 樣本內中位成交符合 0.5～20 億的上市股 {len(universe)}，本次評估 {len(codes)} 檔，每檔最多 {broker_limit} 家分點")

    bench_chart = yahoo_chart("^TWII", "5y")
    if not bench_chart:
        return {"verdict": "資料不足", "notes": ["讀不到加權指數，分點評估停止。"]}
    bench = bench_chart["bars"]

    is_end = date.fromisoformat(OOS_START) - timedelta(days=1)
    hist_end = date.fromisoformat(calendar[-1])
    pair_rows = []
    stock_fail = []
    blocked = None
    scanned = 0
    for n_i, code in enumerate(codes, 1):
        try:
            brokers = fetch_top_brokers(code, TW_START, is_end)[:broker_limit]
        except SourceBlocked as exc:
            blocked = str(exc)
            log(f"[BRK] Fubon 封鎖：{exc}")
            break
        except Exception as exc:
            stock_fail.append({"code": code, "error": str(exc)})
            continue
        chart = yahoo_chart(f"{code}.TW", "5y")
        if not chart:
            stock_fail.append({"code": code, "error": "no yahoo bars"})
            continue
        bars = chart["bars"]
        scanned += 1
        for broker in brokers:
            try:
                history = fetch_broker_history(code, broker, BROKER_HIST_START, hist_end)
            except SourceBlocked as exc:
                blocked = str(exc)
                break
            if len(history) < 30:
                continue
            buy_days = sum(1 for r in history if r["net"] > 0 and r["date"] < OOS_START)
            pos = sorted(r["net"] for r in history if r["net"] > 0 and r["date"] < OOS_START)
            if len(pos) < 4:
                continue
            thresh = int(max(10, pos[int(len(pos) * 0.75)]))
            is_events = _dormant_events(history, bars, bench, thresh, None, OOS_START)
            stats = _pair_is_stats(is_events, bars, bench)
            if not stats:
                continue
            pair_rows.append(
                {
                    "code": code,
                    "name": (companies.get(code) or {}).get("name") or code,
                    "broker": broker["name"],
                    "b": broker["b"],
                    "bhid": broker["bhid"],
                    "thresh": thresh,
                    "buy_days_is": buy_days,
                    "buy_total_is": sum(pos),
                    "max_buy_is": max(pos) if pos else 0,
                    "is": stats,
                    "history": history,
                    "bars": bars,
                }
            )
        if blocked:
            break
        if n_i % 5 == 0 or n_i == len(codes):
            log(f"[BRK] {n_i}/{len(codes)} 檔，累積配對 {len(pair_rows)}")

    # Specificity uses in-sample win rates of the same broker on other sampled stocks.
    by_broker = defaultdict(list)
    for row in pair_rows:
        if row["is"]["n"] >= 3:
            by_broker[row["broker"]].append((row["code"], row["is"]["win"]))

    selected = []
    eligible = []
    for row in pair_rows:
        st = row["is"]
        others = [w for c, w in by_broker.get(row["broker"], []) if c != row["code"]]
        other_avg = mean(others) if others else None
        specificity = None if other_avg is None else st["win"] - other_avg
        row["specificity"] = specificity
        row["other_avg"] = other_avg
        eligible.append(row)
        if (
            4 <= st["n"] <= 40
            and row["buy_days_is"] <= 220
            and row["thresh"] >= 10
            and st["win"] >= 65.0
            and st["wavg"] >= 2.5
            and row["buy_total_is"] >= 1000
            and row["max_buy_is"] >= 100
            and st["cont"] is not None
            and st["cont"] >= 60.0
            and specificity is not None
            and specificity >= 5.0
        ):
            selected.append(row)

    def oos_trades(pairs, horizon):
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
                trade = {
                    "date": ev["date"],
                    "code": row["code"],
                    "broker": row["broker"],
                    "gross": fwd,
                    "excess_ew": None if mkt is None else fwd - mkt,
                    "excess_mkt": None if mkt is None else fwd - mkt,
                }
                trades.append(trade)
        return trades

    oos = {}
    for h in HORIZONS:
        sel_tr = oos_trades(selected, h)
        oos[str(h)] = summarize_trades(sel_tr, horizon=h, cost_pct=TW_ROUND_TRIP_PCT)
        oos[str(h)]["verdict"] = verdict_from_oos(
            oos[str(h)], min_dates=BROKER_MIN_DATES[h], min_trades=BROKER_MIN_TRADES[h]
        )

    # Permutation: random eligible pairs of the same count, scored on OOS date-mean excess vs TWII.
    rng = random.Random(11)
    null = {h: [] for h in HORIZONS}
    observed = {}
    for h in HORIZONS:
        obs = oos[str(h)].get("date_mean_excess_ew")
        observed[h] = obs
        if not selected or not eligible or obs is None:
            continue
        pool = eligible
        k = min(len(selected), len(pool))
        for _ in range(400):
            draw = rng.sample(pool, k) if k <= len(pool) else pool
            summary = summarize_trades(oos_trades(draw, h), horizon=h, cost_pct=TW_ROUND_TRIP_PCT)
            val = summary.get("date_mean_excess_ew")
            if val is not None:
                null[h].append(val)

    perm = {}
    for h in HORIZONS:
        perm[str(h)] = {
            "observed_date_mean_excess": observed[h],
            "null_mean": round(mean(null[h]), 4) if null[h] else None,
            "p_value": permutation_pvalue(observed[h], null[h]) if observed[h] is not None else None,
            "draws": len(null[h]),
        }

    # Published list: cannot be true OOS because selection used history through 2026-12-22.
    published = json.loads((ROOT / "special_brokers.json").read_text(encoding="utf-8"))
    published_oos_after = "2026-12-23"
    published_note = (
        f"網站黃金配對 {len(published.get('pairs') or [])} 組、掃描 {published.get('scanned_stocks')} 檔，"
        f"產生時間 {published.get('generated_at')}。每組樣本內事件只有 "
        f"{min(p['big_n3'] for p in published['pairs'])}～{max(p['big_n3'] for p in published['pairs'])} 次。"
        "名單用同一段歷史挑選並計算勝率，不能當成樣本外證據。"
        f"名單公布後至本次評估的交易日太少，無法用 {published_oos_after} 之後的資料驗證。"
    )

    verdicts = [oos[str(h)]["verdict"] for h in HORIZONS]
    if blocked and scanned == 0:
        verdict = "資料不足"
    elif all(v == "資料不足" for v in verdicts):
        verdict = "資料不足"
    elif all(v == "有效" for v in verdicts):
        # Still require permutation support.
        pvals = [perm[str(h)]["p_value"] for h in HORIZONS]
        if all(p is not None and p <= 0.05 for p in pvals):
            verdict = "有效"
        else:
            verdict = "看不出優勢"
    else:
        verdict = "看不出優勢" if any(v != "資料不足" for v in verdicts) else "資料不足"

    # Drop bulky history/bars from the saved pair list.
    selected_public = [
        {
            "code": r["code"],
            "name": r["name"],
            "broker": r["broker"],
            "thresh": r["thresh"],
            "is_n": r["is"]["n"],
            "is_win": round(r["is"]["win"], 2),
            "is_wavg": round(r["is"]["wavg"], 2),
            "is_cont": None if r["is"]["cont"] is None else round(r["is"]["cont"], 2),
            "specificity": None if r["specificity"] is None else round(r["specificity"], 2),
        }
        for r in selected
    ]
    return {
        "verdict": verdict,
        "blocked": blocked,
        "universe_listed_mid": len(universe),
        "requested_stocks": len(codes),
        "scanned_stocks": scanned,
        "stock_fail": stock_fail[:30],
        "n_stock_fail": len(stock_fail),
        "broker_limit": broker_limit,
        "pairs_evaluated": len(pair_rows),
        "pairs_selected_in_sample": len(selected),
        "selected_pairs": selected_public,
        "oos": oos,
        "permutation": perm,
        "published_list": {
            "pairs": len(published.get("pairs") or []),
            "scanned_stocks": published.get("scanned_stocks"),
            "generated_at": published.get("generated_at"),
            "event_n_min": min(p["big_n3"] for p in published["pairs"]),
            "event_n_max": max(p["big_n3"] for p in published["pairs"]),
            "note": published_note,
            "verdict": "資料不足",
        },
        "notes": [
            "分點候選只用樣本內期間（至 2024-12-31）的成交中位數與該期間主力分點名單，避免用到樣本外資訊。",
            "沉寂後大買的門檻、勝率、延續率與專屬度都只在樣本內計算，再到 2025-01-01 之後驗證。",
            "Fubon 公開頁的分點歷史視為該交易日資料，進場仍用下一交易日開盤。",
            "Yahoo 台股日線用於分點事件的開收盤；與證交所日資料可能有微小差異。",
            published_note,
        ],
    }


def overall_from(parts: list[str]) -> str:
    if parts and all(p == "資料不足" for p in parts):
        return "資料不足"
    if parts and all(p == "有效" for p in parts):
        return "有效"
    return "看不出優勢"


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--skip-tw-download", action="store_true")
    parser.add_argument("--skip-brokers", action="store_true")
    parser.add_argument("--broker-stocks", type=int, default=120)
    parser.add_argument("--broker-limit", type=int, default=12)
    parser.add_argument("--tw-end", default="")
    args = parser.parse_args()

    end = date.fromisoformat(args.tw_end) if args.tw_end else datetime.now().date()
    log(f"評估開始，台股 {TW_START} ～ {end}，樣本外自 {OOS_START}")
    panel, tw_meta = load_tw_panel(TW_START, end, log=log)
    if tw_meta.get("inst_missing_sessions"):
        try:
            retry_missing_inst(panel, log=log)
            tw_meta["inst_missing_sessions"] = sum(1 for e in panel if not e.get("inst"))
        except SourceBlocked as exc:
            tw_meta["blocked"] = str(exc)
    if len(panel) < 80:
        raise SystemExit(f"台股交易日太少：{len(panel)}")

    companies = load_companies()
    try:
        themes = load_themes()
    except Exception as exc:
        themes = {"as_of": None, "themes": [], "error": str(exc)}

    book = build_tw_book(panel)
    tw = evaluate_tw(book, companies, themes)
    us = evaluate_us()
    brokers = {"skipped": True, "verdict": "資料不足"} if args.skip_brokers else evaluate_brokers(
        book, companies, args.broker_stocks, args.broker_limit
    )

    tw_keys = [k for k in tw if not k.startswith("_")]
    us_keys = [k for k in us if k.startswith("us_")]
    report = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "oos_start": OOS_START,
        "cost": {
            "tw_round_trip_pct": TW_ROUND_TRIP_PCT,
            "tw_note": "0.1425% 手續費乘二加 0.3% 證交稅，未含券商折扣與滑價。",
            "us_round_trip_pct": US_ROUND_TRIP_PCT,
            "us_note": "假設佣金 0，來回合計 0.10% 作為價差與滑價。",
        },
        "timing": {
            "entry": "訊號資料實際可得後的下一交易日開盤",
            "exit_5": "進場日起算第 5 個交易日收盤（訊號日 T，出場 T+5 收盤）",
            "exit_20": "進場日起算第 20 個交易日收盤（訊號日 T，出場 T+20 收盤）",
            "intraday": "盤中規則只能用收盤日資料近似",
        },
        "tw_panel": tw_meta,
        "taiwan": tw,
        "us": us,
        "brokers": brokers,
        "bugs_in_legacy_backtest": [
            "backtest.py 的美股超額用 SPY 訊號日收盤到之後收盤，個股卻是次日開盤進場，基準含有個股沒吃到的隔夜段。",
            "backtest.py 的 summarize 主要印毛報酬，成本只在最後一行估算，且沒有樣本內外分割與信賴區間。",
            "backtest.py 台股樣本從 2025-12-22 開始，長度不足以做樣本外。",
            "backtest.py 美股候選沒有先要求族群資金移入。",
            "舊回測的台股量比用 20 日均量，網站收盤後規則是相對前一日成交金額。",
        ],
    }
    RESULTS.parent.mkdir(parents=True, exist_ok=True)
    RESULTS.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    log(f"已寫入 {RESULTS}")
    for key in tw_keys:
        log(f"  {tw[key]['name']}: {tw[key]['verdict']}")
    for key in us_keys:
        log(f"  {us[key]['name']}: {us[key]['verdict']}")
    log(f"  分點黃金配對重做: {brokers.get('verdict')}")


if __name__ == "__main__":
    main()
