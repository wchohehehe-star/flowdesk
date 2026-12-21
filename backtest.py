"""Backtest the flowdesk rules on free public history (TWSE daily data, Yahoo US daily bars).

Run:  python backtest.py
TW panel is cached under .cache/ so repeat runs are fast. Research only: past results
do not guarantee future returns. TW returns use a dividend-chained adjusted close;
US bars are split-adjusted only. Neither models slippage or your actual fees.
"""

from __future__ import annotations

import json
import time
import urllib.parse
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from statistics import mean, median

from common import NETWORK_ERRORS, TW_TZ, fetch_json, parse_number
from tw_data import (
    COMMON_CODE,
    EXCLUDED_INDUSTRIES,
    find_quote_table,
    industry_name,
    load_companies,
    signed_change,
)
from us_sectors import SECTORS, window_stats

CACHE_FILE = Path(__file__).resolve().parent / ".cache" / "tw_panel_v3.json"
TW_START = date(2025, 12, 22)
TW_COST = 0.585  # approx round trip: 0.1425% fee x2 + 0.3% sell tax, before broker discounts
HORIZONS = (5, 20)


def pct(part: int, total: int) -> float:
    return part / total * 100 if total else 0.0


def summarize(label: str, trades: list[dict]) -> None:
    """trades: one row per signal (symbol, date, fwd dict, excess dict). Date-level stats lead."""
    print(f"\n### {label}")
    if not trades:
        print("  沒有成交樣本")
        return
    for h in HORIZONS:
        rows = [t for t in trades if t["fwd"].get(h) is not None]
        if not rows:
            continue
        by_date: dict[str, list[dict]] = defaultdict(list)
        for row in rows:
            by_date[row["date"]].append(row)
        date_rets = [mean(r["fwd"][h] for r in day) for day in by_date.values()]
        date_exc = [mean(r["excess"][h] for r in day) for day in by_date.values()]
        wins = sum(1 for r in rows if r["fwd"][h] > 0)
        print(
            f"  {h} 日: 訊號日 {len(by_date)} 天 / {len(rows)} 筆 | "
            f"每日平均報酬 >0 的天數 {pct(sum(1 for x in date_rets if x > 0), len(date_rets)):.1f}% | "
            f"每日平均報酬 {mean(date_rets):+.2f}% | 超額 {mean(date_exc):+.2f} 個百分點 | "
            f"個股勝率 {pct(wins, len(rows)):.1f}% | 個股平均 {mean([r['fwd'][h] for r in rows]):+.2f}% | "
            f"中位 {median([r['fwd'][h] for r in rows]):+.2f}%"
        )


# ---------------- Taiwan panel ----------------

def fetch_tw_day(day: date):
    time.sleep(0.4)  # TWSE throttles bursts with HTTP 403; go gently.
    compact = day.strftime("%Y%m%d")
    try:
        payload = fetch_json(f"https://www.twse.com.tw/exchangeReport/MI_INDEX?response=json&date={compact}&type=ALLBUT0999", timeout=25)
        if payload.get("stat") != "OK":
            return None
        table = find_quote_table(payload)
        fields = table["fields"]
        rows = {}
        for raw in table.get("data") or []:
            item = dict(zip(fields, raw))
            code = str(item.get("證券代號", "")).strip()
            close = parse_number(item.get("收盤價"))
            value = parse_number(item.get("成交金額"))
            if not COMMON_CODE.match(code) or close <= 0 or value <= 0:
                continue
            change = signed_change(item.get("漲跌(+/-)"), item.get("漲跌價差"))
            previous = close - change
            rows[code] = [
                parse_number(item.get("開盤價")),
                parse_number(item.get("最高價")),
                parse_number(item.get("最低價")),
                close,
                round(change / previous * 100, 4) if previous else 0.0,
                value,
                parse_number(item.get("成交股數")),
            ]
        inst = {}
        time.sleep(0.2)
        try:
            fund = fetch_json(f"https://www.twse.com.tw/fund/T86?response=json&date={compact}&selectType=ALLBUT0999", timeout=25)
            if fund.get("stat") == "OK":
                for raw in fund.get("data") or []:
                    inst[str(raw[0]).strip()] = [
                        parse_number(raw[4]) + parse_number(raw[7]),
                        parse_number(raw[10]),
                        parse_number(raw[18]),
                    ]
        except NETWORK_ERRORS:
            pass
        return {"date": day.isoformat(), "rows": rows, "inst": inst}
    except NETWORK_ERRORS:
        return None


def fetch_inst_day(day: date) -> tuple[date, dict]:
    compact = day.strftime("%Y%m%d")
    time.sleep(0.2)
    try:
        fund = fetch_json(f"https://www.twse.com.tw/fund/T86?response=json&date={compact}&selectType=ALLBUT0999", timeout=25)
        if fund.get("stat") != "OK":
            return day, {}
        inst = {}
        for raw in fund.get("data") or []:
            inst[str(raw[0]).strip()] = [
                parse_number(raw[4]) + parse_number(raw[7]),
                parse_number(raw[10]),
                parse_number(raw[18]),
            ]
        return day, inst
    except NETWORK_ERRORS:
        return day, {}


def load_tw_panel() -> list[dict]:
    if CACHE_FILE.exists():
        print(f"[TW] 使用快取 {CACHE_FILE}")
        panel = json.loads(CACHE_FILE.read_text(encoding="utf-8"))
        missing = [date.fromisoformat(entry["date"]) for entry in panel if not entry["inst"]]
        if missing:
            print(f"[TW] 補抓法人資料 {len(missing)} 天（分批慢抓，避免證交所限流）…", flush=True)
            by_date = {entry["date"]: entry for entry in panel}
            for start in range(0, len(missing), 25):
                got = 0
                for day in missing[start : start + 25]:
                    _, inst = fetch_inst_day(day)
                    if inst:
                        by_date[day.isoformat()]["inst"] = inst
                        got += 1
                    time.sleep(0.75)
                CACHE_FILE.write_text(json.dumps(panel), encoding="utf-8")
                done = min(start + 25, len(missing))
                print(f"  法人補抓進度 {done}/{len(missing)}（本批成功 {got} 天）", flush=True)
                if done < len(missing):
                    time.sleep(10)
            have = sum(1 for entry in panel if entry["inst"])
            print(f"[TW] 補抓完成，法人資料共 {have}/{len(panel)} 天", flush=True)
        return panel
    end = datetime.now(TW_TZ).date()
    days = []
    cursor = TW_START
    while cursor <= end:
        if cursor.weekday() < 5:
            days.append(cursor)
        cursor += timedelta(days=1)
    print(f"[TW] 抓 {len(days)} 個平日上市資料（證交所 MI_INDEX + T86）…抓不到會自動補抓")
    started = time.time()
    by_date: dict[str, dict] = {}
    pending = days
    for round_no in range(3):
        workers = 2
        with ThreadPoolExecutor(max_workers=workers) as pool:
            fetched = [day for day in pool.map(fetch_tw_day, pending) if day]
        for entry in fetched:
            by_date[entry["date"]] = entry
        pending = [d for d in days if d.isoformat() not in by_date]
        print(f"  第 {round_no + 1} 輪: 已有 {len(by_date)} 天，還缺 {len(pending)} 個平日（含假日）")
        if not pending:
            break
        time.sleep(3)
    panel = [by_date[k] for k in sorted(by_date)]
    # Dates whose T86 fetch failed still get their institutional rows retried on their own.
    missing_inst = [date.fromisoformat(d["date"]) for d in panel if not d["inst"]]
    if missing_inst:
        print(f"  補抓法人資料：{len(missing_inst)} 天")
        with ThreadPoolExecutor(max_workers=2) as pool:
            inst_results = list(pool.map(fetch_inst_day, missing_inst))
        inst_by_date = {d.isoformat(): v for d, v in inst_results if v}
        for entry in panel:
            if entry["date"] in inst_by_date:
                entry["inst"] = inst_by_date[entry["date"]]
    CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
    CACHE_FILE.write_text(json.dumps(panel), encoding="utf-8")
    print(f"[TW] 抓到 {len(panel)} 個交易日，{time.time() - started:.0f} 秒")
    return panel


def run_tw() -> None:
    companies, _ = load_companies()
    panel = load_tw_panel()
    print(f"\n===== 台股回測（只上市，{panel[0]['date']} ～ {panel[-1]['date']}）=====")

    # Per-stock series with a dividend-chained adjusted close for total returns.
    series: dict[str, list[dict]] = defaultdict(list)
    for day_index, entry in enumerate(panel):
        growth: dict[str, float] = {}
        for code, (open_, high, low, close, chg, value, shares) in entry["rows"].items():
            bars = series[code]
            if bars:
                adj_prev = bars[-1]["adj_close"]
                adj_close = adj_prev * (1 + chg / 100) if chg > -100 else close
            else:
                adj_close = close
            growth[code] = adj_close / close if close else 1.0
            bars.append(
                {
                    "idx": day_index,
                    "date": entry["date"],
                    "open": open_,
                    "high": high,
                    "low": low,
                    "close": close,
                    "chg": chg,
                    "value": value,
                    "shares": shares,
                    "adj_close": adj_close,
                    "adj_factor": growth[code],
                }
            )

    def forward(bar_index_in_series: int, bars: list[dict], horizon: int):
        """Buy next bar open, exit close `horizon` bars after entry. Returns % or None."""
        if bar_index_in_series + horizon >= len(bars):
            return None
        entry_bar = bars[bar_index_in_series + 1]
        exit_bar = bars[bar_index_in_series + horizon]
        entry_price = entry_bar["open"] * entry_bar["adj_factor"] if entry_bar["open"] > 0 else entry_bar["adj_close"]
        if entry_price <= 0:
            return None
        return (exit_bar["adj_close"] / entry_price - 1) * 100

    # Sector share per industry per trading day (listed only).
    sector_share: list[dict[str, float]] = []
    sector_change: list[dict[str, float]] = []
    for entry in panel:
        totals: dict[str, float] = defaultdict(float)
        weighted: dict[str, float] = defaultdict(float)
        total = 0.0
        for code, row in entry["rows"].items():
            info = companies.get(code)
            if not info or info["industry"] in EXCLUDED_INDUSTRIES:
                continue
            totals[info["industry"]] += row[5]
            weighted[info["industry"]] += row[5] * row[4]
            total += row[5]
        sector_share.append({k: v / total * 100 for k, v in totals.items()} if total else {})
        sector_change.append({k: weighted[k] / totals[k] for k in totals if totals[k]})

    # Universe forward returns per day index (for excess), liquidity >= 50M.
    universe_fwd: dict[tuple[int, int], float] = {}
    for code, bars in series.items():
        for i, bar in enumerate(bars):
            if bar["value"] < 50_000_000:
                continue
            for h in HORIZONS:
                fwd = forward(i, bars, h)
                if fwd is not None:
                    key = (bar["idx"], h)
                    universe_fwd[key] = universe_fwd.get(key, 0.0) + fwd
    universe_count: dict[tuple[int, int], int] = defaultdict(int)
    for code, bars in series.items():
        for i, bar in enumerate(bars):
            if bar["value"] < 50_000_000:
                continue
            for h in HORIZONS:
                if forward(i, bars, h) is not None:
                    universe_count[(bar["idx"], h)] += 1
    universe_mean = {k: universe_fwd[k] / universe_count[k] for k in universe_count if universe_count[k]}

    screen_trades, pick_trades, streak_trades = [], [], []
    for code, bars in series.items():
        info = companies.get(code)
        if not info or info["industry"] in EXCLUDED_INDUSTRIES:
            continue
        industry = info["industry"]
        for i, bar in enumerate(bars):
            day_index = bar["idx"]
            if day_index == 0:
                continue
            fwd = {h: forward(i, bars, h) for h in HORIZONS}
            if all(v is None for v in fwd.values()):
                continue
            excess = {
                h: (fwd[h] - universe_mean[(day_index, h)]) if fwd[h] is not None and (day_index, h) in universe_mean else None
                for h in HORIZONS
            }
            excess = {h: v for h, v in excess.items() if v is not None}
            inst = panel[day_index]["inst"].get(code)
            if (
                inst
                and bar["value"] >= 100_000_000
                and inst[2] > 0
                and (inst[0] > 0 or inst[1] > 0)
                and 0 < bar["chg"] < 9.5
            ):
                screen_trades.append({"date": bar["date"], "fwd": fwd, "excess": excess, "net": {h: (fwd[h] - TW_COST) for h in fwd if fwd[h] is not None}})
            streak = 0
            for k in range(day_index, max(-1, day_index - 5), -1):
                inst_k = panel[k]["inst"].get(code)
                if inst_k and inst_k[2] > 0:
                    streak += 1
                else:
                    break
            if streak >= 3 and bar["value"] >= 100_000_000 and 0 < bar["chg"] < 9.5:
                streak_trades.append({"date": bar["date"], "fwd": fwd, "excess": excess, "net": {h: (fwd[h] - TW_COST) for h in fwd if fwd[h] is not None}})
            # Sector inflow + intraday-candidate proxy evaluated at the close.
            delta = sector_share[day_index].get(industry, 0) - sector_share[day_index - 1].get(industry, 0)
            if delta >= 0.2 and sector_change[day_index].get(industry, 0) > 0:
                if i >= 20:
                    prior = [b["shares"] for b in bars[i - 20 : i]]
                    rvol = bar["shares"] / (sum(prior) / len(prior)) if prior and sum(prior) else 0
                else:
                    rvol = 0
                span = bar["high"] - bar["low"]
                pressure = ((bar["close"] - bar["low"]) - (bar["high"] - bar["close"])) / span * 100 if span > 0 else 0
                if (
                    0.5 <= bar["chg"] < 8.5
                    and bar["value"] >= 50_000_000
                    and pressure >= 20
                    and rvol >= 1.0
                    and (not inst or inst[2] >= 0)
                ):
                    pick_trades.append({"date": bar["date"], "fwd": fwd, "excess": excess, "net": {h: (fwd[h] - TW_COST) for h in fwd if fwd[h] is not None}})

    summarize("台股法人觀察名單（收盤後：法人買超 + 上漲 + 成交>=1億）", screen_trades)
    summarize("台股法人連買3日+（連買至少3天 + 上漲 + 成交>=1億）", streak_trades)
    summarize("台股族群候選（收盤近似版：資金移入族群 + 量價條件）", pick_trades)
    for label, trades in (("台股法人名單", screen_trades), ("台股法人連買3日+", streak_trades), ("台股族群候選", pick_trades)):
        net_rows = [t for t in trades if t["fwd"].get(20) is not None]
        if net_rows:
            print(f"  [估] {label} 20 日平均報酬扣交易成本約 0.585% 後: {mean([t['net'][20] for t in net_rows]):+.2f}%")


# ---------------- US bars ----------------

def fetch_us_bars(symbol: str) -> dict | None:
    path = urllib.parse.quote(symbol)
    for host in ("query1", "query2"):
        try:
            url = f"https://{host}.finance.yahoo.com/v8/finance/chart/{path}?range=3y&interval=1d"
            result = fetch_json(url, timeout=25)["chart"]["result"][0]
            break
        except NETWORK_ERRORS:
            continue
    else:
        return None
    quote = result["indicators"]["quote"][0]
    offset = (result.get("meta") or {}).get("gmtoffset") or -5 * 3600
    tz = timezone(timedelta(seconds=offset))
    bars = []
    for i, stamp in enumerate(result.get("timestamp") or []):
        values = [quote[key][i] for key in ("open", "high", "low", "close", "volume")]
        if None in values:
            continue
        bars.append({"date": datetime.fromtimestamp(stamp, tz).date().isoformat(), **dict(zip(("open", "high", "low", "close", "volume"), values))})
    return {"bars": bars}


def run_us() -> None:
    symbols = ["SPY"] + [s for etf, _, holdings in SECTORS for s in [etf, *holdings]]
    symbols = list(dict.fromkeys(symbols))
    print(f"\n[US] 抓 {len(symbols)} 檔 Yahoo 日線（3 年）…")
    with ThreadPoolExecutor(max_workers=8) as pool:
        fetched = dict(zip(symbols, pool.map(fetch_us_bars, symbols)))
    data = {s: d["bars"] for s, d in fetched.items() if d and d["bars"]}
    if "SPY" not in data:
        print("  讀不到 SPY，略過美股回測")
        return
    spy_close = {b["date"]: b["close"] for b in data["SPY"]}
    spy_dates = sorted(spy_close)
    print(f"===== 美股回測（{spy_dates[0]} ～ {spy_dates[-1]}）=====")

    def spy_ret20(day: str):
        i = spy_dates.index(day) if day in spy_close else None
        if i is None or i < 20:
            return None
        return (spy_close[spy_dates[i]] / spy_close[spy_dates[i - 20]] - 1) * 100

    def forward(bars, i, h):
        if i + h >= len(bars):
            return None
        entry = bars[i + 1]["open"]
        if entry <= 0:
            return None
        return (bars[i + h]["close"] / entry - 1) * 100

    # Universe mean per date index position is approximated per calendar date.
    pick_trades = []
    seen: set[tuple[str, str]] = set()
    for symbol, bars in data.items():
        if symbol == "SPY":
            continue
        tuples = [(0, b["high"], b["low"], b["close"], b["volume"]) for b in bars]
        for i, bar in enumerate(bars):
            if i < 21:
                continue
            stats = window_stats(tuples[: i + 1], 5)
            stats20 = window_stats(tuples[: i + 1], 20)
            if not stats or not stats20:
                continue
            bench20 = spy_ret20(bar["date"])
            if bench20 is None:
                continue
            prior_vols = [b["volume"] for b in bars[i - 20 : i]]
            rvol = bar["volume"] / (sum(prior_vols) / len(prior_vols)) if prior_vols else 0
            if stats["cmf"] >= 0.05 and stats["ret"] > 0 and (stats20["ret"] - bench20) > 0 and rvol >= 0.9:
                key = (symbol, bar["date"])
                if key in seen:
                    continue
                seen.add(key)
                fwd = {h: forward(bars, i, h) for h in HORIZONS}
                if all(v is None for v in fwd.values()):
                    continue
                spy_fwd = {}
                j = spy_dates.index(bar["date"]) if bar["date"] in spy_close else None
                if j is not None:
                    for h in HORIZONS:
                        if j + h < len(spy_dates):
                            spy_fwd[h] = (spy_close[spy_dates[j + h]] / spy_close[spy_dates[j]] - 1) * 100
                excess = {h: fwd[h] - spy_fwd[h] for h in HORIZONS if fwd.get(h) is not None and h in spy_fwd}
                pick_trades.append({"date": bar["date"], "fwd": fwd, "excess": excess})
    summarize("美股族群內候選（CMF5>=0.05 + 5日漲 + 20日強於SPY + 量比>=0.9，次日開盤買）", pick_trades)


if __name__ == "__main__":
    run_tw()
    run_us()
    print("\n註：台股是上市股、美股未含交易成本與滑價；訊號每天重複計算、持有期重疊，樣本之間不獨立。過去≠未來。")
