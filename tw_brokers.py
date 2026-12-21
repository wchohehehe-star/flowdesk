"""Free Taiwan broker-branch win-rate backtest using public Fubon e-Broker & Yahoo daily bars."""

from __future__ import annotations

import re
import threading
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from statistics import mean

from common import CACHE, NETWORK_ERRORS, TW_TZ, USER_AGENT, fetch_json, parse_number

FUBON_BASE = "https://fubon-ebrokerdj.fbs.com.tw/z/zc/zco"
CODE_RE = re.compile(r"^[0-9A-Za-z]{4,6}$")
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
                    bars.append({
                        "date": datetime.fromtimestamp(ts, tz).strftime("%Y/%m/%d"),
                        "open": float(o),
                        "close": float(c),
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
    buy_rets = {5: [], 20: []}
    sell_rets = {5: [], 20: []}
    buy_ex = {5: [], 20: []}
    sell_ex = {5: [], 20: []}
    buy_ex20_pairs: list[tuple[int, float]] = []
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
        for h in (5, 20):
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
                    if h == 20:
                        buy_ex20_pairs.append((net, ex))
                        yearly_ex20.setdefault(dt[:4], []).append(ex)
            else:
                sell_rets[h].append(ret)
                if ex is not None:
                    sell_ex[h].append(ex)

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

    return {
        "name": broker["name"],
        "days": len(history),
        "recent_5d": recent_5d,
        "recent_20d": recent_20d,
        "buy_n5": len(buy_rets[5]),
        "buy_win5": win_rate(buy_rets[5], True),
        "buy_avg5": round(mean(buy_rets[5]), 2) if buy_rets[5] else None,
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
        "sell_n5": len(sell_rets[5]),
        "sell_win5": win_rate(sell_rets[5], False),
        "sell_exwin5": win_rate(sell_ex[5], False),
        "yearly20": yearly,
    }


def build_broker_report(code: str, broker_limit: int = 12) -> dict:
    code = code.strip().upper()
    if not CODE_RE.match(code):
        raise ValueError("請輸入正確的台股代號（例如 2330）")
    name, bars = _fetch_price_series(code)
    idx_by_date = {b["date"]: i for i, b in enumerate(bars)}
    bench_bars = CACHE.get("twii:5y", 3600, _fetch_benchmark)
    bench_idx = {b["date"]: i for i, b in enumerate(bench_bars)}

    now = datetime.now(TW_TZ).date()
    end_str = f"{now.year}-{now.month}-{now.day}"
    top_start = now - timedelta(days=30)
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

    results = [_eval_broker(b, h, bars, idx_by_date, bench_bars, bench_idx) for b, h in zip(picked, histories) if h]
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


def get_broker_report(code: str) -> dict:
    clean = code.strip().upper()
    return CACHE.get(f"tw:brokers:{clean}:v5y2", 1800, lambda: build_broker_report(clean))


def _fetch_one_report(stock: dict) -> tuple[dict, dict | None]:
    try:
        rep = CACHE.get(f"tw:brokers:{stock['code']}:v5y2", 1800, lambda: build_broker_report(stock["code"], broker_limit=8))
        return stock, rep
    except Exception:
        return stock, None


def build_broker_scan(limit: int = 8) -> dict:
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
    pool_stocks.sort(key=lambda x: x["value"], reverse=True)
    targets = pool_stocks[:limit]

    with ThreadPoolExecutor(max_workers=4) as ex:
        reports = list(ex.map(_fetch_one_report, targets))

    # Build cross-stock baseline per broker to measure stock-specific edge
    broker_pool: dict[str, list[tuple[str, float]]] = {}
    for stock, rep in reports:
        if not rep:
            continue
        for b in rep["brokers"]:
            score = b.get("big_exwin20") if b.get("big_exwin20") is not None else b.get("buy_exwin20")
            if score is not None and b.get("buy_n20", 0) >= 20:
                broker_pool.setdefault(b["name"], []).append((stock["code"], score))

    picks = []
    for stock, rep in reports:
        if not rep:
            continue
        hits = []
        for b in rep["brokers"]:
            big_win = b.get("big_exwin20")
            big_avg = b.get("big_exwavg20")
            exwin = b.get("buy_exwin20")
            exavg = b.get("buy_exavg20")
            score_win = big_win if big_win is not None else exwin
            score_avg = big_avg if big_avg is not None else exavg
            if (
                score_win is not None
                and b.get("buy_n20", 0) >= 30
                and score_win >= 55.0
                and (score_avg or 0) > 0
                and b.get("recent_5d", 0) > 0
            ):
                others = [w for c, w in broker_pool.get(b["name"], []) if c != stock["code"]]
                other_avg = round(mean(others), 1) if others else None
                specificity = round(score_win - other_avg, 1) if other_avg is not None else None
                hits.append({
                    "code": stock["code"],
                    "name": stock["name"],
                    "sector": stock["sector"],
                    "price": stock["price"],
                    "change_pct": stock["change_pct"],
                    "broker": b["name"],
                    "recent_5d": b["recent_5d"],
                    "recent_20d": b["recent_20d"],
                    "buy_n20": b["buy_n20"],
                    "buy_win20": b["buy_win20"],
                    "buy_exwin20": exwin,
                    "buy_exavg20": exavg,
                    "big_thresh": b.get("big_thresh"),
                    "big_n20": b.get("big_n20"),
                    "big_exwin20": big_win,
                    "big_exwavg20": big_avg,
                    "other_avg": other_avg,
                    "specificity": specificity,
                })
        hits.sort(
            key=lambda x: (
                (x["specificity"] or 0) > 0,
                x["big_exwin20"] if x["big_exwin20"] is not None else (x["buy_exwin20"] or 0),
                x["big_exwavg20"] if x["big_exwavg20"] is not None else (x["buy_exavg20"] or 0),
            ),
            reverse=True,
        )
        picks.extend(hits[:2])

    picks.sort(
        key=lambda x: (
            x["specificity"] if x["specificity"] is not None else 0,
            x["big_exwin20"] if x["big_exwin20"] is not None else (x["buy_exwin20"] or 0),
            x["big_exwavg20"] if x["big_exwavg20"] is not None else (x["buy_exavg20"] or 0),
        ),
        reverse=True,
    )
    return {
        "generated_at": datetime.now(TW_TZ).strftime("%Y-%m-%d %H:%M:%S"),
        "scanned": len(targets),
        "picks": picks,
    }


def get_broker_scan() -> dict:
    return CACHE.get("tw:brokers:scan:v5y2", 900, lambda: build_broker_scan(limit=8))


def start_broker_warmer() -> None:
    """Pre-build the (slow) auto-scan in the background so the first click is instant."""

    def _loop() -> None:
        while True:
            try:
                CACHE.get("tw:brokers:scan:v5y2", 0, lambda: build_broker_scan(limit=8))
            except Exception:
                pass
            time.sleep(720)

    threading.Thread(target=_loop, name="broker-warmer", daemon=True).start()
