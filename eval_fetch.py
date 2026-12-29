"""Rate-limited, disk-cached fetchers for public TWSE, Yahoo, and Fubon pages.

If a source blocks access, callers record the gap. This module does not rotate
identities, solve challenges, or otherwise bypass a block.
"""

from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from common import TW_TZ, parse_number
from tw_data import COMMON_CODE, find_quote_table, signed_change

ROOT = Path(__file__).resolve().parent
CACHE = ROOT / ".cache" / "eval"
USER_AGENT = "Mozilla/5.0 (flowdesk research; public-data evaluation)"
FUBON_BASE = "https://fubon-ebrokerdj.fbs.com.tw/z/zc/zco"
BROKER_LINK_RE = re.compile(r"zco0\.djhtm\?a=[^&'\"]+&b=([^&'\"]+)&BHID=([^&'\"]+)[^>]*>([^<]+)<")
HIST_ROW_RE = re.compile(
    r"<TD[^>]*>(\d{4}/\d{2}/\d{2})</TD>\s*"
    r"<TD[^>]*>([0-9,\-]+)</TD>\s*"
    r"<TD[^>]*>([0-9,\-]+)</TD>\s*"
    r"<TD[^>]*>([0-9,\-]+)</TD>\s*"
    r"<TD[^>]*>([0-9,\-]+)</TD>",
    re.IGNORECASE,
)

TW_SLEEP = 0.45
YAHOO_SLEEP = 0.25
FUBON_SLEEP = 0.8


class SourceBlocked(RuntimeError):
    pass


def _ensure(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def cache_json(path: Path):
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
    return None


def write_json(path: Path, payload) -> None:
    _ensure(path)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def http_get(url: str, *, timeout: float = 30, decode: str | None = None, retries: int = 3):
    last_error = None
    for attempt in range(retries):
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as response:
                raw = response.read()
                status = getattr(response, "status", 200)
                if status in {401, 403, 429, 503}:
                    raise SourceBlocked(f"HTTP {status} for {url}")
                if decode:
                    return raw.decode(decode, "ignore")
                return raw
        except urllib.error.HTTPError as exc:
            last_error = exc
            if exc.code in {401, 403, 429}:
                raise SourceBlocked(f"HTTP {exc.code} for {url}") from exc
            if exc.code == 404:
                raise
            time.sleep(1.5 * (attempt + 1))
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_error = exc
            time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"failed {url}: {last_error}")


def fetch_json(url: str, *, timeout: float = 30):
    raw = http_get(url, timeout=timeout)
    return json.loads(raw)


def tw_day_path(day: date) -> Path:
    return CACHE / "tw_days" / f"{day.isoformat()}.json"


def fetch_tw_day(day: date) -> dict | None:
    path = tw_day_path(day)
    cached = cache_json(path)
    if cached and (cached.get("rows") or cached.get("holiday")):
        return None if cached.get("holiday") else cached
    compact = day.strftime("%Y%m%d")
    time.sleep(TW_SLEEP)
    try:
        payload = fetch_json(
            f"https://www.twse.com.tw/exchangeReport/MI_INDEX?response=json&date={compact}&type=ALLBUT0999"
        )
    except SourceBlocked:
        raise
    except Exception:
        return None
    if payload.get("stat") != "OK":
        write_json(path, {"date": day.isoformat(), "holiday": True, "rows": {}, "inst": {}})
        return None
    try:
        table = find_quote_table(payload)
    except RuntimeError:
        return None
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
        rows[code] = {
            "open": parse_number(item.get("開盤價")),
            "high": parse_number(item.get("最高價")),
            "low": parse_number(item.get("最低價")),
            "close": close,
            "chg": round(change / previous * 100, 4) if previous else 0.0,
            "value": value,
            "shares": parse_number(item.get("成交股數")),
        }
    inst = {}
    time.sleep(0.25)
    try:
        fund = fetch_json(
            f"https://www.twse.com.tw/fund/T86?response=json&date={compact}&selectType=ALLBUT0999"
        )
        if fund.get("stat") == "OK":
            for raw in fund.get("data") or []:
                code = str(raw[0]).strip()
                if not COMMON_CODE.match(code):
                    continue
                inst[code] = {
                    "foreign": parse_number(raw[4]) + parse_number(raw[7]),
                    "trust": parse_number(raw[10]),
                    "dealer": parse_number(raw[11]),
                    "inst": parse_number(raw[18]),
                }
    except SourceBlocked:
        raise
    except Exception:
        inst = {}
    entry = {"date": day.isoformat(), "rows": rows, "inst": inst, "holiday": False}
    if rows:
        write_json(path, entry)
        return entry
    return None


def load_tw_panel(start: date, end: date, log=print) -> tuple[list[dict], dict]:
    days = []
    cursor = start
    while cursor <= end:
        if cursor.weekday() < 5:
            days.append(cursor)
        cursor += timedelta(days=1)
    panel = []
    missing = []
    blocked = None
    inst_missing = 0
    for i, day in enumerate(days, 1):
        try:
            entry = fetch_tw_day(day)
        except SourceBlocked as exc:
            blocked = str(exc)
            log(f"[TW] 來源封鎖，停止抓取：{exc}")
            break
        if entry and entry.get("rows"):
            panel.append(entry)
            if not entry.get("inst"):
                inst_missing += 1
        else:
            cached = cache_json(tw_day_path(day))
            if not (cached and cached.get("holiday")):
                missing.append(day.isoformat())
        if i % 40 == 0 or i == len(days):
            log(f"[TW] {i}/{len(days)} 平日，交易日 {len(panel)}，缺 {len(missing)}，法人缺 {inst_missing}")
    meta = {
        "requested_weekdays": len(days),
        "sessions": len(panel),
        "missing_weekdays": missing,
        "inst_missing_sessions": inst_missing,
        "blocked": blocked,
        "start": panel[0]["date"] if panel else None,
        "end": panel[-1]["date"] if panel else None,
    }
    return panel, meta


def retry_missing_inst(panel: list[dict], log=print) -> int:
    filled = 0
    for entry in panel:
        if entry.get("inst"):
            continue
        day = date.fromisoformat(entry["date"])
        compact = day.strftime("%Y%m%d")
        time.sleep(0.5)
        try:
            fund = fetch_json(
                f"https://www.twse.com.tw/fund/T86?response=json&date={compact}&selectType=ALLBUT0999"
            )
        except SourceBlocked:
            raise
        except Exception:
            continue
        if fund.get("stat") != "OK":
            continue
        inst = {}
        for raw in fund.get("data") or []:
            code = str(raw[0]).strip()
            if not COMMON_CODE.match(code):
                continue
            inst[code] = {
                "foreign": parse_number(raw[4]) + parse_number(raw[7]),
                "trust": parse_number(raw[10]),
                "dealer": parse_number(raw[11]),
                "inst": parse_number(raw[18]),
            }
        if inst:
            entry["inst"] = inst
            write_json(tw_day_path(day), entry)
            filled += 1
    log(f"[TW] 補回法人資料 {filled} 天")
    return filled


def load_companies() -> dict:
    path = CACHE / "tw_companies.json"
    cached = cache_json(path)
    if cached:
        return cached
    payload = fetch_json("https://openapi.twse.com.tw/v1/opendata/t187ap03_L")
    found = {}
    from tw_data import industry_name

    for item in payload:
        code = str(item.get("公司代號", "")).strip()
        if COMMON_CODE.match(code):
            found[code] = {
                "name": str(item.get("公司簡稱", "")).strip() or code,
                "industry": industry_name(item.get("產業別")),
            }
    write_json(path, found)
    return found


def load_themes() -> dict:
    path = CACHE / "tw_themes.json"
    cached = cache_json(path)
    if cached:
        return cached
    from tw_data import load_themes as _load

    book = _load()
    write_json(path, book)
    return book


def yahoo_chart(symbol: str, range_: str = "5y") -> dict | None:
    safe = urllib.parse.quote(symbol, safe="")
    path = CACHE / "yahoo" / f"{safe}_{range_}.json"
    cached = cache_json(path)
    if cached and cached.get("bars"):
        return cached
    last_error = None
    for host in ("query1", "query2"):
        time.sleep(YAHOO_SLEEP)
        url = f"https://{host}.finance.yahoo.com/v8/finance/chart/{safe}?range={range_}&interval=1d&events=div%2Csplit"
        try:
            payload = fetch_json(url, timeout=25)
            result = payload["chart"]["result"][0]
        except SourceBlocked:
            raise
        except Exception as exc:
            last_error = exc
            continue
        quote = result["indicators"]["quote"][0]
        adj = ((result["indicators"].get("adjclose") or [{}])[0] or {}).get("adjclose")
        offset = (result.get("meta") or {}).get("gmtoffset")
        if offset is None:
            offset = 8 * 3600 if symbol.endswith(".TW") or symbol.startswith("^TW") else -5 * 3600
        tz = timezone(timedelta(seconds=offset))
        bars = []
        stamps = result.get("timestamp") or []
        for i, stamp in enumerate(stamps):
            o, h, l, c, v = (quote[k][i] for k in ("open", "high", "low", "close", "volume"))
            if None in (o, h, l, c):
                continue
            adj_c = adj[i] if adj and i < len(adj) and adj[i] is not None else c
            factor = (adj_c / c) if c else 1.0
            bars.append(
                {
                    "date": datetime.fromtimestamp(stamp, tz).date().isoformat(),
                    "open": float(o) * factor,
                    "high": float(h) * factor,
                    "low": float(l) * factor,
                    "close": float(adj_c),
                    "raw_close": float(c),
                    "volume": float(v or 0),
                }
            )
        if not bars:
            continue
        out = {"symbol": symbol, "bars": bars, "adjusted": bool(adj)}
        write_json(path, out)
        return out
    return None if last_error else None


def fubon_html(url: str) -> str:
    path = CACHE / "fubon" / (urllib.parse.quote(url, safe="")[-180:] + ".html")
    if path.exists():
        return path.read_text(encoding="utf-8")
    time.sleep(FUBON_SLEEP)
    html = http_get(url, timeout=25, decode="big5")
    _ensure(path)
    path.write_text(html, encoding="utf-8")
    return html


def fetch_top_brokers(code: str, start: date, end: date) -> list[dict]:
    start_str = f"{start.year}-{start.month}-{start.day}"
    end_str = f"{end.year}-{end.month}-{end.day}"
    url = f"{FUBON_BASE}/zco.djhtm?a={urllib.parse.quote(code)}&e={start_str}&f={end_str}"
    html = fubon_html(url)
    seen = set()
    brokers = []
    for b_id, bhid, name in BROKER_LINK_RE.findall(html):
        name = name.strip()
        if b_id in seen or not name:
            continue
        seen.add(b_id)
        brokers.append({"b": b_id, "bhid": bhid, "name": name})
    return brokers


def fetch_broker_history(code: str, broker: dict, start: date, end: date) -> list[dict]:
    start_str = f"{start.year}-{start.month}-{start.day}"
    end_str = f"{end.year}-{end.month}-{end.day}"
    url = (
        f"{FUBON_BASE}/zco0/zco0.djhtm"
        f"?a={urllib.parse.quote(code)}&b={broker['b']}&BHID={broker['bhid']}"
        f"&c=E&D={start_str}&E={end_str}&ver=V3"
    )
    try:
        html = fubon_html(url)
    except SourceBlocked:
        raise
    except Exception:
        return []
    rows = []
    for dt, buy, sell, _tot, net in HIST_ROW_RE.findall(html):
        iso = dt.replace("/", "-")
        rows.append(
            {
                "date": iso,
                "buy": int(parse_number(buy)),
                "sell": int(parse_number(sell)),
                "net": int(parse_number(net)),
            }
        )
    rows.sort(key=lambda r: r["date"])
    return rows
