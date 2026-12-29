"""Free Taiwan broker-branch win-rate backtest using public Fubon e-Broker & Yahoo daily bars."""

from __future__ import annotations

import json
import re
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from statistics import mean, median

from common import CACHE, NETWORK_ERRORS, TW_TZ, USER_AGENT, fetch_json, parse_number

FUBON_BASE = "https://fubon-ebrokerdj.fbs.com.tw/z/zc/zco"
CODE_RE = re.compile(r"^[0-9A-Za-z]{4,6}$")
SAMPLE_MIN = 20


def sample_wins(pct, sample_n) -> int:
    n = int(sample_n or 0)
    if pct is None or n <= 0:
        return 0
    return int(round(float(pct) * n / 100.0))


def sample_label(pct, sample_n) -> str:
    n = int(sample_n or 0)
    if n <= 0:
        return "沒有樣本"
    wins = sample_wins(pct, n)
    pct_text = "—" if pct is None else f"{pct}%"
    return f"{pct_text}（{n} 次中 {wins} 次）"


def pair_sample_status(sample_n) -> str:
    n = int(sample_n or 0)
    if n < SAMPLE_MIN:
        return "觀察中（樣本太少）"
    return "樣本已滿 20 次，仍待樣本外驗證"
BROKER_LINK_RE = re.compile(r"zco0\.djhtm\?a=[^&'\"]+&b=([^&'\"]+)&BHID=([^&'\"]+)[^>]*>([^<]+)<")
HIST_ROW_RE = re.compile(
    r"<TD[^>]*>(\d{4}/\d{2}/\d{2})</TD>\s*"
    r"<TD[^>]*>([0-9,\-]+)</TD>\s*"
    r"<TD[^>]*>([0-9,\-]+)</TD>\s*"
    r"<TD[^>]*>([0-9,\-]+)</TD>\s*"
    r"<TD[^>]*>([0-9,\-]+)</TD>",
    re.IGNORECASE,
)


def _fetch_big5(url: str, timeout: float = 15) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("big5", "ignore")


def _fetch_price_series(code: str) -> tuple[str, list[dict]]:
    for suffix in (".TW", ".TWO"):
        sym = urllib.parse.quote(f"{code}{suffix}")
        for host in ("query1", "query2"):
            url = f"https://{host}.finance.yahoo.com/v8/finance/chart/{sym}?range=5y&interval=1d"
            try:
                res = fetch_json(url, timeout=15)["chart"]["result"][0]
                quote = res["indicators"]["quote"][0]
                meta = res.get("meta") or {}
                offset = meta.get("gmtoffset") or 8 * 3600
                tz = timezone(timedelta(seconds=offset))
                bars = []
                for i, ts in enumerate(res.get("timestamp") or []):
                    o, c = quote["open"][i], quote["close"][i]
                    if o is None or c is None or o <= 0 or c <= 0:
                        continue
                    low = quote["low"][i]
                    bars.append({
                        "date": datetime.fromtimestamp(ts, tz).strftime("%Y/%m/%d"),
                        "open": float(o),
                        "close": float(c),
                        "low": float(low) if low else min(float(o), float(c)),
                    })
                if bars:
                    name = meta.get("shortName") or meta.get("longName") or code
                    return name, bars
            except NETWORK_ERRORS:
                continue
    raise RuntimeError(f"找不到 {code} 的日線行情，請確認股票代號")


def _fetch_top_brokers(code: str, start_str: str, end_str: str) -> list[dict]:
    url = f"{FUBON_BASE}/zco.djhtm?a={urllib.parse.quote(code)}&e={start_str}&f={end_str}"
    html = _fetch_big5(url)
    seen = set()
    brokers = []
    for b_id, bhid, name in BROKER_LINK_RE.findall(html):
        name = name.strip()
        if b_id in seen or not name:
            continue
        seen.add(b_id)
        brokers.append({"b": b_id, "bhid": bhid, "name": name})
    return brokers


def _fetch_broker_history(code: str, broker: dict, start_str: str, end_str: str) -> list[dict]:
    url = (
        f"{FUBON_BASE}/zco0/zco0.djhtm"
        f"?a={urllib.parse.quote(code)}&b={broker['b']}&BHID={broker['bhid']}"
        f"&c=E&D={start_str}&E={end_str}&ver=V3"
    )
    try:
        html = _fetch_big5(url)
    except NETWORK_ERRORS:
        return []
    rows = []
    for dt, buy, sell, _tot, net in HIST_ROW_RE.findall(html):
        rows.append({
            "date": dt,
            "buy": int(parse_number(buy)),
            "sell": int(parse_number(sell)),
            "net": int(parse_number(net)),
        })
    return rows


def _fetch_benchmark() -> list[dict]:
    sym = urllib.parse.quote("^TWII")
    for host in ("query1", "query2"):
        url = f"https://{host}.finance.yahoo.com/v8/finance/chart/{sym}?range=5y&interval=1d"
        try:
            res = fetch_json(url, timeout=15)["chart"]["result"][0]
            quote = res["indicators"]["quote"][0]
            meta = res.get("meta") or {}
            offset = meta.get("gmtoffset") or 8 * 3600
            tz = timezone(timedelta(seconds=offset))
            bars = []
            for i, ts in enumerate(res.get("timestamp") or []):
                o, c = quote["open"][i], quote["close"][i]
                if o is None or c is None or o <= 0 or c <= 0:
                    continue
                bars.append({
                    "date": datetime.fromtimestamp(ts, tz).strftime("%Y/%m/%d"),
                    "open": float(o),
                    "close": float(c),
                })
            if bars:
                return bars
        except NETWORK_ERRORS:
            continue
    return []


def _eval_broker(broker: dict, history: list[dict], bars: list[dict], idx_by_date: dict[str, int],
                 bench_bars: list[dict], bench_idx: dict[str, int]) -> dict:
    buy_rets = {3: [], 5: [], 20: []}
    sell_rets = {3: [], 5: [], 20: []}
    buy_ex = {3: [], 5: [], 20: []}
    sell_ex = {3: [], 5: [], 20: []}
    buy_ex20_pairs: list[tuple[int, float]] = []
    buy_ex3_pairs: list[tuple[int, float, bool]] = []
    buy_cont_pairs: list[tuple[int, float, float, bool]] = []
    yearly_ex20: dict[str, list[float]] = {}
    recent_5d = 0
    recent_20d = 0
    recent_dates_5 = {b["date"] for b in bars[-5:]}
    recent_dates_20 = {b["date"] for b in bars[-20:]}

    for row in history:
        dt = row["date"]
        net = row["net"]
        if dt in recent_dates_5:
            recent_5d += net
        if dt in recent_dates_20:
            recent_20d += net
        idx = idx_by_date.get(dt)
        if idx is None or net == 0:
            continue
        bidx = bench_idx.get(dt)
        prev_close = bars[idx - 1]["close"] if idx > 0 else None
        day_down = prev_close is not None and bars[idx]["close"] <= prev_close
        ex_by_h: dict[int, float] = {}
        for h in (3, 5, 20):
            if idx + h >= len(bars):
                continue
            entry = bars[idx + 1]["open"]
            exit_p = bars[idx + h]["close"]
            if entry <= 0:
                continue
            ret = (exit_p / entry - 1) * 100
            bench_ret = None
            if bidx is not None and bidx + h < len(bench_bars):
                b_entry = bench_bars[bidx + 1]["open"]
                if b_entry > 0:
                    bench_ret = (bench_bars[bidx + h]["close"] / b_entry - 1) * 100
            ex = (ret - bench_ret) if bench_ret is not None else None
            if net > 0:
                buy_rets[h].append(ret)
                if ex is not None:
                    buy_ex[h].append(ex)
                    ex_by_h[h] = ex
                    if h == 3:
                        buy_ex3_pairs.append((net, ex, day_down))
                    if h == 20:
                        buy_ex20_pairs.append((net, ex))
                        yearly_ex20.setdefault(dt[:4], []).append(ex)
            else:
                sell_rets[h].append(ret)
                if ex is not None:
                    sell_ex[h].append(ex)
        if net > 0 and 3 in ex_by_h and 20 in ex_by_h:
            buy_cont_pairs.append((net, ex_by_h[3], ex_by_h[20], day_down))

    def win_rate(vals: list[float], positive: bool = True):
        if not vals:
            return None
        hits = sum(1 for v in vals if (v > 0 if positive else v < 0))
        return round(hits / len(vals) * 100, 1)

    yearly = [
        {
            "year": int(year),
            "win": win_rate(vals, True) if len(vals) >= 10 else None,
            "n": len(vals),
        }
        for year, vals in sorted(yearly_ex20.items())
    ]

    big_thresh = None
    big_n20 = 0
    big_exwin20 = None
    big_exwavg20 = None
    if len(buy_ex20_pairs) >= 12:
        nets_sorted = sorted(n for n, _ in buy_ex20_pairs)
        p75 = nets_sorted[int(len(nets_sorted) * 0.75)]
        big_pairs = [(n, e) for n, e in buy_ex20_pairs if n >= p75]
        if big_pairs:
            big_thresh = int(p75)
            big_n20 = len(big_pairs)
            big_exwin20 = win_rate([e for _, e in big_pairs], True)
            total_w = sum(n for n, _ in big_pairs)
            if total_w > 0:
                big_exwavg20 = round(sum(n * e for n, e in big_pairs) / total_w, 2)

    big_thresh3 = None
    big_n3 = 0
    big_exwin3 = None
    big_exwavg3 = None
    fast3 = None
    weak_big_n3 = 0
    weak_big_exwin3 = None
    weak_big_exwavg3 = None
    if len(buy_ex3_pairs) >= 12:
        nets3_sorted = sorted(n for n, _, _ in buy_ex3_pairs)
        p75_3 = nets3_sorted[int(len(nets3_sorted) * 0.75)]
        big3_pairs = [(n, e, d) for n, e, d in buy_ex3_pairs if n >= p75_3]
        if big3_pairs:
            big_thresh3 = int(p75_3)
            big_n3 = len(big3_pairs)
            big_exwin3 = win_rate([e for _, e, _ in big3_pairs], True)
            total_w3 = sum(n for n, _, _ in big3_pairs)
            if total_w3 > 0:
                big_exwavg3 = round(sum(n * e for n, e, _ in big3_pairs) / total_w3, 2)
            fast3 = round(sum(1 for _, e, _ in big3_pairs if e >= 2.0) / len(big3_pairs) * 100, 1)
            weak3_pairs = [(n, e) for n, e, d in big3_pairs if d]
            weak_big_n3 = len(weak3_pairs)
            if weak3_pairs:
                weak_big_exwin3 = win_rate([e for _, e in weak3_pairs], True)
                weak_total_w = sum(n for n, _ in weak3_pairs)
                if weak_total_w > 0:
                    weak_big_exwavg3 = round(sum(n * e for n, e in weak3_pairs) / weak_total_w, 2)

    cont_n = 0
    cont_rate = None
    cont_given3 = None
    cont_exwavg20 = None
    if len(buy_cont_pairs) >= 12:
        nets_c_sorted = sorted(n for n, _, _, _ in buy_cont_pairs)
        p75_c = nets_c_sorted[int(len(nets_c_sorted) * 0.75)]
        big_c_pairs = [(n, e3, e20, d) for n, e3, e20, d in buy_cont_pairs if n >= p75_c]
        if big_c_pairs:
            cont_n = len(big_c_pairs)
            cont_rate = round(
                sum(1 for _, e3, e20, _ in big_c_pairs if e3 > 0 and e20 > 0) / len(big_c_pairs) * 100, 1
            )
            given3 = [e20 for _, e3, e20, _ in big_c_pairs if e3 > 0]
            if given3:
                cont_given3 = round(sum(1 for e20 in given3 if e20 > 0) / len(given3) * 100, 1)
            total_wc = sum(n for n, _, _, _ in big_c_pairs)
            if total_wc > 0:
                cont_exwavg20 = round(sum(n * e20 for n, _, e20, _ in big_c_pairs) / total_wc, 2)

    return {
        "name": broker["name"],
        "b": broker["b"],
        "bhid": broker["bhid"],
        "days": len(history),
        "recent_5d": recent_5d,
        "recent_20d": recent_20d,
        "buy_n5": len(buy_rets[5]),
        "buy_win5": win_rate(buy_rets[5], True),
        "buy_avg5": round(mean(buy_rets[5]), 2) if buy_rets[5] else None,
        "buy_n3": len(buy_rets[3]),
        "buy_n20": len(buy_rets[20]),
        "buy_win20": win_rate(buy_rets[20], True),
        "buy_avg20": round(mean(buy_rets[20]), 2) if buy_rets[20] else None,
        "buy_exwin5": win_rate(buy_ex[5], True),
        "buy_exavg5": round(mean(buy_ex[5]), 2) if buy_ex[5] else None,
        "buy_exwin20": win_rate(buy_ex[20], True),
        "buy_exavg20": round(mean(buy_ex[20]), 2) if buy_ex[20] else None,
        "big_thresh": big_thresh,
        "big_n20": big_n20,
        "big_exwin20": big_exwin20,
        "big_exwavg20": big_exwavg20,
        "big_thresh3": big_thresh3,
        "big_n3": big_n3,
        "big_exwin3": big_exwin3,
        "big_exwavg3": big_exwavg3,
        "fast3": fast3,
        "weak_big_n3": weak_big_n3,
        "weak_big_exwin3": weak_big_exwin3,
        "weak_big_exwavg3": weak_big_exwavg3,
        "cont_n": cont_n,
        "cont_rate": cont_rate,
        "cont_given3": cont_given3,
        "cont_exwavg20": cont_exwavg20,
        "buy_exwin3": win_rate(buy_ex[3], True),
        "buy_exavg3": round(mean(buy_ex[3]), 2) if buy_ex[3] else None,
        "sell_n5": len(sell_rets[5]),
        "sell_win5": win_rate(sell_rets[5], False),
        "sell_exwin5": win_rate(sell_ex[5], False),
        "yearly20": yearly,
    }


def _eval_dormant(broker: dict, history: list[dict], bars: list[dict], idx_by_date: dict[str, int],
                  bench_bars: list[dict], bench_idx: dict[str, int]) -> dict:
    """Dormant-branch events: a big buy after >=15 trading days with no buying.

    Frequent in/out branches (buying most days) produce few such events and are
    filtered out downstream; quiet branches that rarely strike are what we want.
    """
    rows = sorted(history, key=lambda r: r["date"])
    buy_days = sum(1 for r in rows if r["net"] > 0)
    pos_nets = sorted(r["net"] for r in rows if r["net"] > 0)
    thresh = None
    if len(pos_nets) >= 4:
        thresh = int(max(10, pos_nets[int(len(pos_nets) * 0.75)]))

    def _wr(vals: list[float]):
        return round(sum(1 for v in vals if v > 0) / len(vals) * 100, 1) if vals else None

    def _fwd_ex(idx: int, bidx, h: int):
        if idx + h >= len(bars):
            return None
        entry = bars[idx + 1]["open"]
        if entry <= 0:
            return None
        ret = (bars[idx + h]["close"] / entry - 1) * 100
        if bidx is None or bidx + h >= len(bench_bars):
            return None
        b_entry = bench_bars[bidx + 1]["open"]
        if b_entry <= 0:
            return None
        return ret - (bench_bars[bidx + h]["close"] / b_entry - 1) * 100

    events: list[tuple[int, float, float | None, bool, int]] = []
    last_buy_idx = None
    for r in rows:
        idx = idx_by_date.get(r["date"])
        if idx is None:
            continue
        if r["net"] > 0:
            gap = idx if last_buy_idx is None else idx - last_buy_idx - 1
            if thresh is not None and r["net"] >= thresh and gap >= 15:
                ex3 = _fwd_ex(idx, bench_idx.get(r["date"]), 3)
                if ex3 is not None:
                    ex20 = _fwd_ex(idx, bench_idx.get(r["date"]), 20)
                    prev_close = bars[idx - 1]["close"] if idx > 0 else None
                    day_down = prev_close is not None and bars[idx]["close"] <= prev_close
                    events.append((r["net"], ex3, ex20, day_down, gap))
            last_buy_idx = idx

    ex3s = [e for _, e, _, _, _ in events]
    cont_given = [e20 for _, e3, e20, _, _ in events if e3 > 0 and e20 is not None]
    both = [e for e in events if e[2] is not None]
    weak = [e for e in events if e[3]]
    total_w = sum(n for n, _, _, _, _ in events)
    return {
        "dormant_buy_days": buy_days,
        "dormant_thresh": thresh,
        "dormant_event_n": len(events),
        "dormant_exwin3": _wr(ex3s),
        "dormant_exwavg3": round(sum(n * e for n, e, _, _, _ in events) / total_w, 2) if total_w else None,
        "dormant_fast3": round(sum(1 for e in ex3s if e >= 2.0) / len(ex3s) * 100, 1) if ex3s else None,
        "dormant_cont_given3": round(sum(1 for e20 in cont_given if e20 > 0) / len(cont_given) * 100, 1) if cont_given else None,
        "dormant_cont_rate": round(sum(1 for _, e3, e20, _, _ in both if e3 > 0 and e20 > 0) / len(both) * 100, 1) if both else None,
        "dormant_avg_gap": round(mean([g for _, _, _, _, g in events]), 1) if events else None,
        "dormant_weak_n": len(weak),
        "dormant_weak_exwin3": _wr([e for _, e, _, _, _ in weak]),
        "dormant_last_date": bars[last_buy_idx]["date"] if last_buy_idx is not None else "",
        "dormant_quiet_now": (len(bars) - 1 - last_buy_idx) if last_buy_idx is not None else len(bars),
        "dormant_buy_total": sum(pos_nets),
        "dormant_sell_total": sum(r["net"] for r in rows if r["net"] < 0),
        "dormant_total_net": sum(r["net"] for r in rows),
        "dormant_max_buy": max(pos_nets) if pos_nets else 0,
        "dormant_event_med": median([n for n, _, _, _, _ in events]) if events else None,
    }


def build_broker_report(code: str, broker_limit: int = 12, top_days: int = 30) -> dict:
    code = code.strip().upper()
    if not CODE_RE.match(code):
        raise ValueError("請輸入正確的台股代號（例如 2330）")
    name, bars = _fetch_price_series(code)
    idx_by_date = {b["date"]: i for i, b in enumerate(bars)}
    bench_bars = CACHE.get("twii:5y", 3600, _fetch_benchmark)
    bench_idx = {b["date"]: i for i, b in enumerate(bench_bars)}

    now = datetime.now(TW_TZ).date()
    end_str = f"{now.year}-{now.month}-{now.day}"
    top_start = now - timedelta(days=top_days)
    top_start_str = f"{top_start.year}-{top_start.month}-{top_start.day}"
    hist_start = now - timedelta(days=1825)
    hist_start_str = f"{hist_start.year}-{hist_start.month}-{hist_start.day}"

    all_brokers = _fetch_top_brokers(code, top_start_str, end_str)
    if not all_brokers:
        raise RuntimeError(f"查不到 {code} 的分點資料")

    picked = all_brokers[:broker_limit]
    for b in all_brokers[broker_limit:]:
        if "凱基-台北" in b["name"] and b not in picked:
            picked.append(b)
            break

    def _history(broker: dict) -> list[dict]:
        key = f"fubon:{code}:{broker['b']}:{broker['bhid']}:{hist_start_str}:{end_str}"
        return CACHE.get(key, 3600, lambda: _fetch_broker_history(code, broker, hist_start_str, end_str))

    with ThreadPoolExecutor(max_workers=6) as pool:
        histories = list(pool.map(_history, picked))

    results = []
    for b, h in zip(picked, histories):
        if not h:
            continue
        ev = _eval_broker(b, h, bars, idx_by_date, bench_bars, bench_idx)
        ev.update(_eval_dormant(b, h, bars, idx_by_date, bench_bars, bench_idx))
        ev["last_big_date"], ev["last_big_net"] = latest_large_buy(h, ev.get("big_thresh3") or 1)
        results.append(ev)
    results.sort(
        key=lambda r: (
            r["buy_n20"] >= 20,
            r.get("big_exwin20") if r.get("big_exwin20") is not None else (r.get("buy_exwin20") or 0),
            r.get("big_exwavg20") if r.get("big_exwavg20") is not None else (r.get("buy_exavg20") or -99),
        ),
        reverse=True,
    )

    return {
        "code": code,
        "name": name,
        "generated_at": datetime.now(TW_TZ).strftime("%Y-%m-%d %H:%M:%S"),
        "period": f"{hist_start.isoformat()} ～ {now.isoformat()}",
        "last_close": round(bars[-1]["close"], 2),
        "last_date": bars[-1]["date"],
        "brokers": results,
    }


WIN_METRIC_KEYS = (
    "buy_win5", "buy_win20", "buy_avg5", "buy_avg20", "buy_exwin5", "buy_exavg5",
    "buy_exwin20", "buy_exavg20", "big_exwin20", "big_exwavg20", "big_exwin3", "big_exwavg3",
    "fast3", "weak_big_exwin3", "weak_big_exwavg3", "cont_rate", "cont_given3", "cont_exwavg20",
    "buy_exwin3", "buy_exavg3", "sell_win5", "sell_exwin5", "yearly20", "sample_wins",
    "sample_text", "specificity", "other_avg", "gain_since", "recent_wins",
)


def latest_large_buy(rows: list[dict], thresh: int) -> tuple[str, int | None]:
    """Latest fetched row whose net buy meets the large-buy threshold."""
    hits = [row for row in rows if (row.get("net") or 0) >= thresh and row.get("date")]
    if not hits:
        return "", None
    latest = max(hits, key=lambda row: str(row.get("date")))
    return str(latest.get("date")), int(latest.get("net"))


def _event_date(row: dict) -> str:
    return str(row.get("last_big_date") or "")


def _observation_count(row: dict) -> int:
    return int(row.get("observations") or row.get("sample_n") or row.get("big_n3") or row.get("buy_n20") or 0)


def public_observation_row(row: dict, kind: str) -> dict:
    """API row for the observation tab. Win-rate metrics stay out of the response."""
    if kind == "single":
        return {
            "name": row.get("name"),
            "broker": row.get("name"),
            "last_big_date": row.get("last_big_date") or "",
            "day_net": row.get("last_big_net"),
            "recent_5d": row.get("recent_5d"),
            "observations": _observation_count(row),
            "b": row.get("b") or "",
            "bhid": row.get("bhid") or "",
        }
    return {
        "code": row.get("code"),
        "name": row.get("name"),
        "sector": row.get("sector"),
        "broker": row.get("broker"),
        "last_big_date": row.get("last_big_date") or "",
        "day_net": row.get("last_big_net"),
        "recent_5d": row.get("recent_5d"),
        "observations": _observation_count(row),
        "b": row.get("b") or "",
        "bhid": row.get("bhid") or "",
        "signal_date": row.get("signal_date") or "",
    }


def sort_observations(rows: list[dict]) -> list[dict]:
    return sorted(rows, key=lambda row: (_event_date(row), _observation_count(row)), reverse=True)


def public_broker_report(payload: dict) -> dict:
    rows = [public_observation_row(row, "single") for row in payload.get("brokers") or []]
    rows.sort(key=lambda row: (row.get("last_big_date") or "", row.get("observations") or 0), reverse=True)
    return {
        "code": payload.get("code"),
        "name": payload.get("name"),
        "generated_at": payload.get("generated_at"),
        "last_date": payload.get("last_date"),
        "brokers": rows,
    }


def public_broker_scan(payload: dict) -> dict:
    rows = sort_observations([public_observation_row(row, "scan") for row in payload.get("picks") or []])
    return {"generated_at": payload.get("generated_at"), "scanned": payload.get("scanned"), "picks": rows}


def public_broker_monitor(payload: dict) -> dict:
    rows = sort_observations([public_observation_row(row, "monitor") for row in payload.get("pairs") or []])
    return {
        "generated_at": payload.get("generated_at"),
        "list_updated_at": payload.get("list_updated_at"),
        "scanned_stocks": payload.get("scanned_stocks"),
        "total_pairs": payload.get("total_pairs"),
        "pairs": rows,
    }


def get_broker_report(code: str) -> dict:
    clean = code.strip().upper()
    return CACHE.get(f"tw:brokers:{clean}:v5y5", 1800, lambda: build_broker_report(clean))


def _fetch_one_report(stock: dict) -> tuple[dict, dict | None]:
    try:
        rep = CACHE.get(f"tw:brokers:{stock['code']}:v5y5", 1800, lambda: build_broker_report(stock["code"], broker_limit=8))
        return stock, rep
    except Exception:
        return stock, None


def build_broker_scan(limit: int = 12) -> dict:
    from tw_sectors import get_tw_sectors

    tw = get_tw_sectors()
    pool_stocks = []
    seen = set()
    for sector in tw["sectors"]:
        for s in sector["stocks"]:
            if s["code"] not in seen:
                seen.add(s["code"])
                pool_stocks.append({
                    "code": s["code"],
                    "name": s["name"],
                    "sector": sector["name"],
                    "price": s["price"],
                    "change_pct": s["change_pct"],
                    "value": s["value"],
                })
    # Mid-size stocks only: informed flow matters where a branch can actually move
    # the price (NT$100M-2B daily trade value), not in mega-caps or illiquid names.
    band_high = sorted(
        (s for s in pool_stocks if 800_000_000 < s["value"] <= 2_000_000_000),
        key=lambda x: x["value"],
        reverse=True,
    )[: limit // 2]
    band_low = sorted(
        (s for s in pool_stocks if 100_000_000 <= s["value"] <= 800_000_000),
        key=lambda x: x["value"],
        reverse=True,
    )[: limit - len(band_high)]
    targets = band_high + band_low

    with ThreadPoolExecutor(max_workers=4) as ex:
        reports = list(ex.map(_fetch_one_report, targets))

    # Build cross-stock baseline per broker to measure stock-specific edge
    broker_pool: dict[str, list[tuple[str, float]]] = {}
    for stock, rep in reports:
        if not rep:
            continue
        for b in rep["brokers"]:
            score = b.get("big_exwin3") if b.get("big_exwin3") is not None else b.get("buy_exwin3")
            if score is not None and (b.get("big_n3", 0) >= 20 or b.get("buy_n20", 0) >= 20):
                broker_pool.setdefault(b["name"], []).append((stock["code"], score))

    picks = []
    for stock, rep in reports:
        if not rep:
            continue
        hits = []
        for b in rep["brokers"]:
            big_win = b.get("big_exwin3")
            big_avg = b.get("big_exwavg3")
            exwin = b.get("buy_exwin20")
            exavg = b.get("buy_exavg20")
            if (
                big_win is not None
                and b.get("big_n3", 0) >= 40
                and big_win >= 52.0
                and (big_avg or 0) > 0
                and (b.get("cont_given3") is None or b.get("cont_given3") >= 55.0)
                and b.get("recent_5d", 0) > 0
            ):
                others = [w for c, w in broker_pool.get(b["name"], []) if c != stock["code"]]
                other_avg = round(mean(others), 1) if others else None
                specificity = round(big_win - other_avg, 1) if other_avg is not None else None
                hits.append({
                    "code": stock["code"],
                    "name": stock["name"],
                    "sector": stock["sector"],
                    "price": stock["price"],
                    "change_pct": stock["change_pct"],
                    "broker": b["name"],
                    "b": b.get("b", ""),
                    "bhid": b.get("bhid", ""),
                    "last_big_date": b.get("last_big_date") or "",
                    "recent_5d": b["recent_5d"],
                    "recent_20d": b["recent_20d"],
                    "buy_n20": b["buy_n20"],
                    "buy_win20": b["buy_win20"],
                    "buy_exwin20": exwin,
                    "buy_exavg20": exavg,
                    "big_thresh": b.get("big_thresh"),
                    "big_n20": b.get("big_n20"),
                    "big_exwin20": big_win,
                    "big_exwavg20": b.get("big_exwavg20"),
                    "big_thresh3": b.get("big_thresh3"),
                    "big_n3": b.get("big_n3"),
                    "big_exwin3": big_win,
                    "big_exwavg3": big_avg,
                    "fast3": b.get("fast3"),
                    "weak_big_n3": b.get("weak_big_n3"),
                    "weak_big_exwin3": b.get("weak_big_exwin3"),
                    "weak_big_exwavg3": b.get("weak_big_exwavg3"),
                    "cont_n": b.get("cont_n"),
                    "cont_rate": b.get("cont_rate"),
                    "cont_given3": b.get("cont_given3"),
                    "cont_exwavg20": b.get("cont_exwavg20"),
                    "buy_exwin3": b.get("buy_exwin3"),
                    "other_avg": other_avg,
                    "specificity": specificity,
                })
        hits.sort(
            key=lambda x: (
                (x["specificity"] or 0) > 0,
                x["big_exwin3"] if x["big_exwin3"] is not None else (x["buy_exwin3"] or 0),
                x["cont_given3"] if x.get("cont_given3") is not None else 0,
                x["big_exwavg3"] if x["big_exwavg3"] is not None else 0,
            ),
            reverse=True,
        )
        picks.extend(hits[:2])

    picks.sort(
        key=lambda x: (
            x["specificity"] if x["specificity"] is not None else 0,
            x["big_exwin3"] if x["big_exwin3"] is not None else (x["buy_exwin3"] or 0),
            x["cont_given3"] if x.get("cont_given3") is not None else 0,
            x["big_exwavg3"] if x["big_exwavg3"] is not None else 0,
        ),
        reverse=True,
    )
    return {
        "generated_at": datetime.now(TW_TZ).strftime("%Y-%m-%d %H:%M:%S"),
        "scanned": len(targets),
        "picks": picks,
    }


def build_broker_observation_scan(limit: int = 12) -> dict:
    """Recent large buys for the observation tab. Not filtered by win rate."""
    from tw_sectors import get_tw_sectors

    tw = get_tw_sectors()
    pool_stocks = []
    seen = set()
    for sector in tw["sectors"]:
        for stock in sector["stocks"]:
            if stock["code"] not in seen:
                seen.add(stock["code"])
                pool_stocks.append({
                    "code": stock["code"],
                    "name": stock["name"],
                    "sector": sector["name"],
                    "value": stock["value"],
                })
    band_high = sorted(
        (stock for stock in pool_stocks if 800_000_000 < stock["value"] <= 2_000_000_000),
        key=lambda item: item["value"],
        reverse=True,
    )[: limit // 2]
    band_low = sorted(
        (stock for stock in pool_stocks if 100_000_000 <= stock["value"] <= 800_000_000),
        key=lambda item: item["value"],
        reverse=True,
    )[: limit - len(band_high)]
    targets = band_high + band_low
    with ThreadPoolExecutor(max_workers=4) as pool:
        reports = list(pool.map(_fetch_one_report, targets))
    picks = []
    for stock, report in reports:
        if not report:
            continue
        for broker in report["brokers"]:
            if (broker.get("recent_5d") or 0) <= 0:
                continue
            picks.append({
                "code": stock["code"],
                "name": stock["name"],
                "sector": stock["sector"],
                "broker": broker["name"],
                "b": broker.get("b", ""),
                "bhid": broker.get("bhid", ""),
                "last_big_date": broker.get("last_big_date") or "",
                "last_big_net": broker.get("last_big_net"),
                "recent_5d": broker.get("recent_5d"),
                "big_n3": broker.get("big_n3"),
            })
    return {
        "generated_at": datetime.now(TW_TZ).strftime("%Y-%m-%d %H:%M:%S"),
        "scanned": len(targets),
        "picks": picks,
    }


def get_broker_scan() -> dict:
    return CACHE.get("tw:brokers:scan:observe", 900, lambda: build_broker_observation_scan(limit=12))


SPECIAL_FILE = Path(__file__).resolve().parent / "special_brokers.json"


def _bar_low(bar: dict) -> float:
    return bar.get("low") or min(bar["open"], bar["close"])


def _swing_low(bars: list[dict], lookback: int = 60) -> float | None:
    """Nearest prior trough still under the latest close."""
    window = bars[-lookback:]
    if len(window) < 5:
        return None
    close = bars[-1]["close"]
    troughs = []
    for index in range(1, len(window) - 1):
        low = _bar_low(window[index])
        if low <= _bar_low(window[index - 1]) and low <= _bar_low(window[index + 1]) and low < close:
            troughs.append(low)
    return round(max(troughs), 2) if troughs else None


def _entry_floor(bars: list[dict], signal_date: str) -> tuple[float | None, int]:
    if not signal_date:
        return None, 0
    lows = []
    started = False
    for bar in bars:
        if bar["date"] == signal_date:
            started = True
        if started:
            lows.append(_bar_low(bar))
    if not lows:
        return None, 0
    return round(min(lows), 2), len(lows)


def _tech_view(bars: list[dict], support: float | None = None) -> dict:
    """One short reading for a stock: where price sits versus the 20-day and 60-day averages."""
    if len(bars) < 21:
        return {"tech_status": "資料不足", "tech_note": "日線還不夠判斷月線。", "ma20": None, "ma60": None}
    closes = [bar["close"] for bar in bars]
    close = closes[-1]
    ma20 = sum(closes[-20:]) / 20
    ma60 = sum(closes[-60:]) / 60 if len(closes) >= 60 else None
    ret5 = (close / closes[-6] - 1) * 100
    dist20 = (close / ma20 - 1) * 100
    if support and close < support:
        status = "跌破支撐"
    elif ma60 and close >= ma20 and close >= ma60 and ret5 >= 0:
        status = "偏多"
    elif close >= ma20:
        status = "站上月線"
    elif ma60 and close >= ma60:
        status = "拉回，還在季線上"
    else:
        status = "偏弱"
    parts = [f"月線 {ma20:.2f}，現價離月線 {dist20:+.1f}%"]
    if ma60:
        parts.append(f"季線 {ma60:.2f}")
    parts.append(f"近 5 日 {ret5:+.1f}%")
    if support:
        parts.append(f"距支撐 {(close / support - 1) * 100:+.1f}%")
    return {
        "tech_status": status,
        "tech_note": "。".join(parts) + "。",
        "ma20": round(ma20, 2),
        "ma60": round(ma60, 2) if ma60 else None,
    }


def _support_level(bars: list[dict], signal_date: str = "") -> tuple[float | None, str]:
    """One price for a short-term follow: the low since the broker bought, or the prior trough."""
    if not bars:
        return None, ""
    close = bars[-1]["close"]
    floor, sessions = _entry_floor(bars, signal_date)
    swing = _swing_low(bars)
    if floor is not None and floor < close and sessions > 1:
        return floor, "進場後低點"
    if swing is not None:
        return swing, "前一個轉折低點"
    if floor is not None and floor < close:
        return floor, "進場後低點"
    return None, ""


def _bars_for(code: str, cache: dict) -> list[dict]:
    if code not in cache:
        try:
            _name, cache[code] = _fetch_price_series(code)
        except RuntimeError:
            cache[code] = []
    return cache[code]


def _buy_start(rows: list[dict]) -> str:
    start = next((i for i, row in enumerate(rows[:3]) if row["net"] > 0), None)
    if start is None:
        return ""
    index = start
    while index + 1 < len(rows) and rows[index + 1]["net"] > 0:
        index += 1
    return rows[index]["date"]


def _price_window(bars: list[dict], signal_date: str) -> tuple[float | None, int | None]:
    if not bars or not signal_date:
        return None, None
    index = next((i for i, bar in enumerate(bars) if bar["date"] == signal_date), None)
    if index is None:
        return None, None
    later = len(bars) - 1 - index
    base = bars[index]["close"]
    if base <= 0:
        return None, later
    gain = (bars[-1]["close"] / base - 1) * 100
    return round(gain, 2), later


def _recent_events(rows: list[dict], bars: list[dict], bench: list[dict], thresh: int) -> tuple[int, int]:
    idx = {bar["date"]: i for i, bar in enumerate(bars)}
    bench_idx = {bar["date"]: i for i, bar in enumerate(bench)}
    events = []
    for row in rows:
        if row["net"] < thresh:
            continue
        at = idx.get(row["date"])
        if at is None or at + 3 >= len(bars) or bars[at + 1]["open"] <= 0:
            continue
        ret = (bars[at + 3]["close"] / bars[at + 1]["open"] - 1) * 100
        bench_at = bench_idx.get(row["date"])
        if bench_at is not None and bench_at + 3 < len(bench) and bench[bench_at + 1]["open"] > 0:
            ret -= (bench[bench_at + 3]["close"] / bench[bench_at + 1]["open"] - 1) * 100
        events.append((row["date"], ret))
    events.sort()
    last = events[-3:]
    wins = sum(1 for _date, ret in last if ret > 0)
    return wins, len(last)


def _check_one_pair(pair: dict, start_str: str, end_str: str, bars_cache: dict, bench: list[dict]) -> dict:
    broker = {"b": pair.get("b", ""), "bhid": pair.get("bhid", ""), "name": pair["broker"]}
    rows = _fetch_broker_history(pair["code"], broker, start_str, end_str) if broker["b"] and broker["bhid"] else []
    recent_1d = rows[0]["net"] if rows else 0
    recent_1d_date = rows[0]["date"] if rows else ""
    recent_3d = sum(r["net"] for r in rows[:3])
    recent_5d = sum(r["net"] for r in rows[:5])
    thresh = pair.get("big_thresh3") or 1
    last_big_date, last_big_net = latest_large_buy(rows, thresh)
    buy_pos = [i for i, r in enumerate(rows) if r["net"] > 0]
    quiet_gap = None
    if buy_pos:
        quiet_gap = (buy_pos[1] - buy_pos[0] - 1) if len(buy_pos) > 1 else buy_pos[0]
    if recent_1d >= thresh and quiet_gap is not None and quiet_gap >= 15:
        signal = "沉寂後進場"
        signal_rank = 4
    elif recent_1d >= thresh:
        signal = "大買進場"
        signal_rank = 3
    elif recent_3d >= thresh or (recent_1d > 0 and recent_3d > 0):
        signal = "開始買入"
        signal_rank = 2
    elif recent_5d > 0:
        signal = "偏多觀察"
        signal_rank = 1
    else:
        signal = "觀望"
        signal_rank = 0
    bars = _bars_for(pair["code"], bars_cache)
    signal_date = _buy_start(rows) if signal_rank >= 2 else ""
    gain, days_later = _price_window(bars, signal_date)
    wins, seen = _recent_events(rows, bars, bench, int(thresh))
    recent_ok = seen < 3 or wins >= 2
    still_early = gain is not None and days_later is not None and days_later <= 3 and gain < 4
    support, support_kind = _support_level(bars, signal_date if signal_rank >= 2 else "")
    tech = _tech_view(bars, support)
    followable = signal_rank >= 2 and still_early and recent_ok
    if signal_rank >= 2 and not recent_ok:
        signal = "近期失效"
        signal_rank = 1
    elif signal_rank >= 2 and gain is None:
        signal = "股價暫缺"
        signal_rank = 1
    elif signal_rank >= 2 and not still_early:
        signal = "股價已先漲"
        signal_rank = 1
    sample_n = pair.get("big_n3") or 0
    return {
        **pair,
        "sample_n": int(sample_n),
        "sample_wins": sample_wins(pair.get("big_exwin3"), sample_n),
        "sample_text": sample_label(pair.get("big_exwin3"), sample_n),
        "sample_too_small": int(sample_n) < SAMPLE_MIN,
        "pair_status": pair_sample_status(sample_n),
        "last_date": recent_1d_date,
        "last_big_date": last_big_date,
        "last_big_net": last_big_net,
        "recent_1d": recent_1d,
        "recent_3d": recent_3d,
        "recent_5d": recent_5d,
        "signal": signal,
        "signal_rank": signal_rank,
        "quiet_gap": quiet_gap,
        "followable": followable,
        "gain_since": gain,
        "days_later": days_later,
        "recent_wins": wins,
        "recent_seen": seen,
        "signal_date": signal_date,
        "support": support,
        "support_kind": support_kind,
        "tech_status": tech["tech_status"],
        "tech_note": tech["tech_note"],
    }


def build_special_monitor() -> dict:
    if not SPECIAL_FILE.exists():
        return {
            "generated_at": datetime.now(TW_TZ).strftime("%Y-%m-%d %H:%M:%S"),
            "scanned_stocks": 0,
            "total_pairs": 0,
            "active_count": 0,
            "pairs": [],
        }
    data = json.loads(SPECIAL_FILE.read_text(encoding="utf-8"))
    pairs = data.get("pairs") or []
    now = datetime.now(TW_TZ).date()
    end_str = f"{now.year}-{now.month}-{now.day}"
    start = now - timedelta(days=365 * 5 + 10)
    start_str = f"{start.year}-{start.month}-{start.day}"
    bench = _fetch_benchmark()
    bars_cache: dict[str, list[dict]] = {}
    for code in dict.fromkeys(pair["code"] for pair in pairs):
        _bars_for(code, bars_cache)

    with ThreadPoolExecutor(max_workers=6) as pool:
        checked = list(pool.map(lambda p: _check_one_pair(p, start_str, end_str, bars_cache, bench), pairs))

    checked.sort(
        key=lambda x: (
            x["signal_rank"],
            x["recent_3d"] if x["signal_rank"] > 0 else 0,
            x.get("specificity") or 0,
            x.get("big_exwin3") or 0,
        ),
        reverse=True,
    )
    active_count = sum(1 for x in checked if x.get("followable"))
    small_sample_count = sum(1 for x in checked if x.get("sample_too_small"))
    return {
        "generated_at": datetime.now(TW_TZ).strftime("%Y-%m-%d %H:%M:%S"),
        "list_updated_at": data.get("generated_at", ""),
        "scanned_stocks": data.get("scanned_stocks", 0),
        "total_pairs": len(pairs),
        "active_count": active_count,
        "small_sample_count": small_sample_count,
        "sample_min": SAMPLE_MIN,
        "pairs": checked,
    }


def get_special_monitor() -> dict:
    return CACHE.get("tw:brokers:monitor:v5", 300, build_special_monitor)


def get_stock_chart(code: str, b: str = "", bhid: str = "", broker_name: str = "", signal_date: str = "") -> dict:
    clean = code.strip().upper()
    if not CODE_RE.match(clean):
        raise ValueError("請輸入正確的台股代號")

    def _build() -> dict:
        name, bars = _fetch_price_series(clean)
        recent = bars[-750:]
        net_by_date: dict[str, int] = {}
        if b and bhid:
            if not re.fullmatch(r"[0-9A-Za-z]{1,12}", b) or not re.fullmatch(r"[0-9A-Za-z]{1,12}", bhid):
                raise ValueError("分點代號不正確")
            now = datetime.now(TW_TZ).date()
            end_str = f"{now.year}-{now.month}-{now.day}"
            start = now - timedelta(days=1100)
            start_str = f"{start.year}-{start.month}-{start.day}"
            rows = _fetch_broker_history(clean, {"b": b, "bhid": bhid, "name": broker_name}, start_str, end_str)
            net_by_date = {r["date"]: r["net"] for r in rows}
        points = [
            {
                "date": bar["date"],
                "open": round(bar["open"], 2),
                "close": round(bar["close"], 2),
                "low": round(_bar_low(bar), 2),
                "net": net_by_date.get(bar["date"], 0),
            }
            for bar in recent
        ]
        support, support_kind = _support_level(recent, signal_date)
        tech = _tech_view(recent, support)
        closes = [p["close"] for p in points]
        last_close = closes[-1] if closes else 0
        prev_close = closes[-2] if len(closes) >= 2 else last_close
        chg_pct = round((last_close / prev_close - 1) * 100, 2) if prev_close else 0.0
        return {
            "code": clean,
            "name": name,
            "broker": broker_name,
            "has_broker": bool(b and bhid),
            "last_close": last_close,
            "change_pct": chg_pct,
            "high": max(closes) if closes else 0,
            "low": min(closes) if closes else 0,
            "support": support,
            "support_kind": support_kind,
            "tech_status": tech["tech_status"],
            "tech_note": tech["tech_note"],
            "ma20": tech["ma20"],
            "ma60": tech["ma60"],
            "points": points,
        }

    key = f"tw:chart:{clean}:{b}:{bhid}:{signal_date}:v3"
    return CACHE.get(key, 300, _build)
