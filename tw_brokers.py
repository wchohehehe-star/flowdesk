"""Free Taiwan broker-branch win-rate backtest using public Fubon e-Broker & Yahoo daily bars."""

from __future__ import annotations

import re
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
            url = f"https://{host}.finance.yahoo.com/v8/finance/chart/{sym}?range=1y&interval=1d"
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


def _eval_broker(broker: dict, history: list[dict], bars: list[dict], idx_by_date: dict[str, int]) -> dict:
    buy_rets = {5: [], 20: []}
    sell_rets = {5: [], 20: []}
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
        for h in (5, 20):
            if idx + h >= len(bars):
                continue
            entry = bars[idx + 1]["open"]
            exit_p = bars[idx + h]["close"]
            if entry <= 0:
                continue
            ret = (exit_p / entry - 1) * 100
            if net > 0:
                buy_rets[h].append(ret)
            else:
                sell_rets[h].append(ret)

    def win_rate(vals: list[float], positive: bool = True):
        if not vals:
            return None
        hits = sum(1 for v in vals if (v > 0 if positive else v < 0))
        return round(hits / len(vals) * 100, 1)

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
        "sell_n5": len(sell_rets[5]),
        "sell_win5": win_rate(sell_rets[5], False),
    }


def build_broker_report(code: str) -> dict:
    code = code.strip().upper()
    if not CODE_RE.match(code):
        raise ValueError("請輸入正確的台股代號（例如 2330）")
    name, bars = _fetch_price_series(code)
    idx_by_date = {b["date"]: i for i, b in enumerate(bars)}

    now = datetime.now(TW_TZ).date()
    end_str = f"{now.year}-{now.month}-{now.day}"
    top_start = now - timedelta(days=30)
    top_start_str = f"{top_start.year}-{top_start.month}-{top_start.day}"
    hist_start = now - timedelta(days=185)
    hist_start_str = f"{hist_start.year}-{hist_start.month}-{hist_start.day}"

    all_brokers = _fetch_top_brokers(code, top_start_str, end_str)
    if not all_brokers:
        raise RuntimeError(f"查不到 {code} 的分點資料")

    # Take top 12 active brokers (guarantee 凱基-台北 is included if present in top 30)
    picked = all_brokers[:12]
    for b in all_brokers[12:]:
        if "凱基-台北" in b["name"] and b not in picked:
            picked.append(b)
            break

    with ThreadPoolExecutor(max_workers=6) as pool:
        histories = list(pool.map(lambda b: _fetch_broker_history(code, b, hist_start_str, end_str), picked))

    results = [_eval_broker(b, h, bars, idx_by_date) for b, h in zip(picked, histories) if h]
    results.sort(key=lambda r: ((r["buy_win20"] or 0), (r["buy_avg20"] or -99)), reverse=True)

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
    return CACHE.get(f"tw:brokers:{clean}", 600, lambda: build_broker_report(clean))


def _scan_one_stock(stock: dict) -> list[dict]:
    try:
        rep = get_broker_report(stock["code"])
    except Exception:
        return []
    hits = []
    for b in rep["brokers"]:
        win20 = b.get("buy_win20")
        if win20 is not None and b.get("buy_n20", 0) >= 5 and win20 >= 60.0 and b.get("recent_5d", 0) > 0:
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
                "buy_win20": win20,
                "buy_avg20": b["buy_avg20"],
                "buy_win5": b["buy_win5"],
            })
    hits.sort(key=lambda x: (x["buy_win20"], x["buy_avg20"] or 0), reverse=True)
    return hits[:2]


def build_broker_scan(limit: int = 15) -> dict:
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

    picks = []
    with ThreadPoolExecutor(max_workers=4) as ex:
        for res in ex.map(_scan_one_stock, targets):
            picks.extend(res)
    picks.sort(key=lambda x: (x["buy_win20"], x["buy_avg20"] or 0), reverse=True)
    return {
        "generated_at": datetime.now(TW_TZ).strftime("%Y-%m-%d %H:%M:%S"),
        "scanned": len(targets),
        "picks": picks,
    }


def get_broker_scan() -> dict:
    return CACHE.get("tw:brokers:scan", 900, build_broker_scan)
