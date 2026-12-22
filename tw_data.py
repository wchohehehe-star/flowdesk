"""Official TWSE / TPEx data loaders."""

from __future__ import annotations

import json
import re
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from pathlib import Path
from statistics import pstdev

from common import NETWORK_ERRORS, TW_TZ, fetch_json, parse_number

SESSION_CACHE = Path(__file__).resolve().parent / ".cache" / "tw_sessions"

COMMON_CODE = re.compile(r"^[1-9]\d{3}$")
MIS_URL = "https://mis.twse.com.tw/stock/api/getStockInfo.jsp?json=1&delay=0&ex_ch="
MIS_BATCH = 150

INDUSTRY_NAMES = {
    "01": "水泥", "02": "食品", "03": "塑膠", "04": "紡織纖維", "05": "電機機械",
    "06": "電器電纜", "08": "玻璃陶瓷", "09": "造紙", "10": "鋼鐵", "11": "橡膠",
    "12": "汽車", "14": "建材營造", "15": "航運", "16": "觀光餐旅", "17": "金融保險",
    "18": "貿易百貨", "19": "綜合", "20": "其他", "21": "化學", "22": "生技醫療",
    "23": "油電燃氣", "24": "半導體", "25": "電腦及週邊", "26": "光電", "27": "通信網路",
    "28": "電子零組件", "29": "電子通路", "30": "資訊服務", "31": "其他電子", "32": "文化創意",
    "33": "農業科技", "34": "電子商務", "35": "綠能環保", "36": "數位雲端", "37": "運動休閒",
    "38": "居家生活", "80": "管理股票", "91": "存託憑證",
}
EXCLUDED_INDUSTRIES = {"管理股票", "存託憑證"}


def signed_change(sign_cell, diff_cell) -> float:
    amount = abs(parse_number(diff_cell))
    sign = str(sign_cell or "")
    if "-" in sign or "green" in sign:
        return -amount
    if "+" in sign or "red" in sign:
        return amount
    return parse_number(diff_cell)


def roc_to_iso(roc: str) -> str:
    text = roc.strip().replace("/", "")
    year = int(text[:3]) + 1911
    return f"{year:04d}-{text[3:5]}-{text[5:7]}"


def compact_to_iso(text: str) -> str:
    text = str(text or "").strip()
    if len(text) == 8 and text.isdigit():
        return f"{text[:4]}-{text[4:6]}-{text[6:]}"
    return text


def iso_to_roc_slash(day: date) -> str:
    return f"{day.year - 1911}/{day.month:02d}/{day.day:02d}"


def iso_compact(day: date) -> str:
    return day.strftime("%Y%m%d")


def recent_days(count: int = 12, start: date | None = None) -> list[date]:
    day = start or datetime.now(TW_TZ).date()
    days = []
    while len(days) < count:
        days.append(day)
        day -= timedelta(days=1)
    return days


def industry_name(code) -> str:
    text = str(code or "").strip()
    if text.isdigit():
        text = text.zfill(2)
    return INDUSTRY_NAMES.get(text, f"其他（{text or '未分類'}）")


def find_quote_table(payload: dict) -> dict:
    for table in payload.get("tables") or []:
        fields = table.get("fields") or []
        if {"證券代號", "成交金額", "收盤價"}.issubset(fields):
            return table
    raise RuntimeError("證交所回應裡沒有收盤行情")


def load_listed(day: date) -> tuple[str, list[dict]]:
    url = (
        "https://www.twse.com.tw/exchangeReport/MI_INDEX"
        f"?response=json&date={iso_compact(day)}&type=ALLBUT0999"
    )
    payload = fetch_json(url)
    if payload.get("stat") != "OK":
        raise RuntimeError(payload.get("stat") or "上市行情尚未公布")
    table = find_quote_table(payload)
    fields = table["fields"]
    rows = []
    for raw in table.get("data") or []:
        item = dict(zip(fields, raw))
        code = str(item.get("證券代號", "")).strip()
        close = parse_number(item.get("收盤價"))
        trade_value = parse_number(item.get("成交金額"))
        if not COMMON_CODE.match(code) or close <= 0 or trade_value <= 0:
            continue
        change = signed_change(item.get("漲跌(+/-)"), item.get("漲跌價差"))
        previous = close - change
        change_pct = (change / previous * 100) if previous else 0.0
        rows.append(
            {
                "code": code,
                "name": str(item.get("證券名稱", "")).strip(),
                "market": "上市",
                "close": close,
                "change_pct": change_pct,
                "trade_value": trade_value,
            }
        )
    return compact_to_iso(payload.get("date") or iso_compact(day)), rows


def load_otc() -> tuple[str, list[dict]]:
    payload = fetch_json("https://www.tpex.org.tw/openapi/v1/tpex_mainboard_daily_close_quotes")
    if not payload:
        raise RuntimeError("櫃買行情是空的")
    quote_date = roc_to_iso(str(payload[0].get("Date", "")))
    rows = []
    for item in payload:
        code = str(item.get("SecuritiesCompanyCode", "")).strip()
        close = parse_number(item.get("Close"))
        trade_value = parse_number(item.get("TransactionAmount"))
        if not COMMON_CODE.match(code) or close <= 0 or trade_value <= 0:
            continue
        change = parse_number(item.get("Change"))
        previous = close - change
        change_pct = (change / previous * 100) if previous else 0.0
        rows.append(
            {
                "code": code,
                "name": str(item.get("CompanyName", "")).strip(),
                "market": "上櫃",
                "close": close,
                "change_pct": change_pct,
                "trade_value": trade_value,
            }
        )
    return quote_date, rows


def load_otc_values(day: date) -> tuple[str, dict[str, float]]:
    """OTC per-stock trade value for one past day (slow endpoint, about 15 seconds)."""
    url = (
        "https://www.tpex.org.tw/www/zh-tw/afterTrading/dailyQuotes"
        f"?date={day.year:04d}%2F{day.month:02d}%2F{day.day:02d}&response=json"
    )
    payload = fetch_json(url, timeout=40)
    table = (payload.get("tables") or [{}])[0]
    fields = table.get("fields") or []
    if "代號" not in fields or "成交金額(元)" not in fields:
        raise RuntimeError("櫃買回應裡沒有成交金額")
    code_at, value_at = fields.index("代號"), fields.index("成交金額(元)")
    values = {}
    for raw in table.get("data") or []:
        code = str(raw[code_at]).strip()
        value = parse_number(raw[value_at])
        if COMMON_CODE.match(code) and value > 0:
            values[code] = value
    if not values or not table.get("date"):
        raise RuntimeError("櫃買這天沒有資料")
    return roc_to_iso(str(table["date"])), values


def load_listed_institutions(day: date) -> tuple[str, dict[str, dict]]:
    url = (
        "https://www.twse.com.tw/fund/T86"
        f"?response=json&date={iso_compact(day)}&selectType=ALLBUT0999"
    )
    payload = fetch_json(url)
    if payload.get("stat") != "OK":
        raise RuntimeError(payload.get("stat") or "上市法人尚未公布")
    found = {}
    for raw in payload.get("data") or []:
        code = str(raw[0]).strip()
        found[code] = {
            "foreign_shares": parse_number(raw[4]) + parse_number(raw[7]),
            "trust_shares": parse_number(raw[10]),
            "dealer_shares": parse_number(raw[11]),
            "inst_shares": parse_number(raw[18]),
        }
    return compact_to_iso(payload.get("date")), found


def load_otc_institutions(day: date) -> tuple[str, dict[str, dict]]:
    url = (
        "https://www.tpex.org.tw/web/stock/3insti/daily_trade/3itrade_hedge_result.php"
        f"?l=zh-tw&o=json&se=EW&t=D&d={iso_to_roc_slash(day)}"
    )
    payload = fetch_json(url)
    table = (payload.get("tables") or [{}])[0]
    found = {}
    for raw in table.get("data") or []:
        if len(raw) < 24:
            continue
        code = str(raw[0]).strip()
        found[code] = {
            "foreign_shares": parse_number(raw[10]),
            "trust_shares": parse_number(raw[13]),
            "dealer_shares": parse_number(raw[22]),
            "inst_shares": parse_number(raw[23]),
        }
    inst_date = roc_to_iso(str(table.get("date") or payload.get("date") or iso_to_roc_slash(day)))
    return inst_date, found


def load_institutions(day_iso: str) -> tuple[dict[str, dict], list[str]]:
    """Listed and OTC institutional flows for one day; whatever is published so far."""
    day = date.fromisoformat(day_iso)
    found: dict[str, dict] = {}
    notes = []
    for label, loader in (("上市", load_listed_institutions), ("上櫃", load_otc_institutions)):
        try:
            inst_date, flows = loader(day)
            if inst_date == day_iso:
                found.update(flows)
            else:
                notes.append(f"{label}法人資料尚未公布")
        except NETWORK_ERRORS as exc:
            notes.append(f"{label}法人資料暫時讀不到（{exc}）")
    return found, notes


def load_inst_streaks(end_iso: str, target_days: int = 5) -> dict[str, dict]:
    """Compute consecutive buy days (up to target_days) from recent TWSE T86 daily files."""
    import time

    start = date.fromisoformat(end_iso)
    daily: list[dict[str, dict]] = []
    for day in recent_days(16, start):
        if day.weekday() >= 5:
            continue
        try:
            _, flows = load_listed_institutions(day)
            if flows:
                daily.append(flows)
                if len(daily) >= target_days:
                    break
        except NETWORK_ERRORS:
            pass
        time.sleep(0.35)
    if not daily:
        return {}
    all_codes = set(daily[0].keys())
    streaks: dict[str, dict] = {}
    for code in all_codes:
        inst_s = foreign_s = trust_s = 0
        for flows in daily:
            row = flows.get(code)
            if row and row["inst_shares"] > 0:
                inst_s += 1
            else:
                break
        for flows in daily:
            row = flows.get(code)
            if row and row["foreign_shares"] > 0:
                foreign_s += 1
            else:
                break
        for flows in daily:
            row = flows.get(code)
            if row and row["trust_shares"] > 0:
                trust_s += 1
            else:
                break
        if inst_s or foreign_s or trust_s:
            streaks[code] = {
                "inst_streak": inst_s,
                "foreign_streak": foreign_s,
                "trust_streak": trust_s,
                "days_checked": len(daily),
            }
    return streaks


def load_companies() -> tuple[dict[str, dict], list[str]]:
    """Common stock code -> name, industry and exchange channel."""
    found: dict[str, dict] = {}
    notes = []
    try:
        for item in fetch_json("https://openapi.twse.com.tw/v1/opendata/t187ap03_L"):
            code = str(item.get("公司代號", "")).strip()
            if COMMON_CODE.match(code):
                found[code] = {
                    "name": str(item.get("公司簡稱", "")).strip() or code,
                    "industry": industry_name(item.get("產業別")),
                    "ex": "tse",
                    "market": "上市",
                }
    except NETWORK_ERRORS as exc:
        notes.append(f"上市公司產業別讀不到（{exc}）")
    try:
        for item in fetch_json("https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap03_O", timeout=25):
            code = str(item.get("SecuritiesCompanyCode", "")).strip()
            if COMMON_CODE.match(code) and code not in found:
                found[code] = {
                    "name": str(item.get("CompanyAbbreviation", "")).strip() or code,
                    "industry": industry_name(item.get("SecuritiesIndustryCode")),
                    "ex": "otc",
                    "market": "上櫃",
                }
    except NETWORK_ERRORS as exc:
        notes.append(f"上櫃公司產業別讀不到，這次只看上市（{exc}）")
    if not found:
        raise RuntimeError("讀不到公司產業別。" + " ".join(notes))
    return found, notes


def _mis_price(item: dict) -> float:
    price = parse_number(item.get("z"))
    if price > 0:
        return price
    for key in ("b", "a"):
        price = parse_number(str(item.get(key) or "").split("_")[0])
        if price > 0:
            return price
    return parse_number(item.get("y"))


def load_live_quotes(companies: dict[str, dict]) -> tuple[dict[str, dict], str, str, list[str]]:
    """TWSE MIS snapshot (about 20 seconds delayed) for every company given."""
    channels = [f"{info['ex']}_{code}.tw" for code, info in companies.items()]
    batches = [channels[start : start + MIS_BATCH] for start in range(0, len(channels), MIS_BATCH)]

    def _one(batch: list[str]):
        try:
            return fetch_json(MIS_URL + "|".join(batch), timeout=8)
        except NETWORK_ERRORS:
            return None

    quotes: dict[str, dict] = {}
    stamp = ("", "")
    failed = 0
    with ThreadPoolExecutor(max_workers=4) as pool:
        payloads = list(pool.map(_one, batches))
    for payload in payloads:
        if not payload:
            failed += 1
            continue
        for item in payload.get("msgArray") or []:
            code = str(item.get("c", "")).strip()
            prev = parse_number(item.get("y"))
            price = _mis_price(item)
            if code not in companies or price <= 0 or prev <= 0:
                continue
            high = parse_number(item.get("h")) or price
            low = parse_number(item.get("l")) or price
            open_price = parse_number(item.get("o"))
            quotes[code] = {
                "price": price,
                "prev": prev,
                "open": open_price if open_price > 0 else None,
                "high": max(high, price),
                "low": min(low, price),
                "value": parse_number(item.get("v")) * 1000 * price,
            }
            stamp = max(stamp, (str(item.get("d") or ""), str(item.get("t") or "")))
    if not quotes:
        raise RuntimeError("證交所即時行情讀不到")
    notes = [f"有 {failed} 批即時行情沒讀到，名單可能少一些股票"] if failed else []
    return quotes, compact_to_iso(stamp[0]), stamp[1], notes


def load_close_quotes() -> tuple[dict[str, dict], str, str, list[str]]:
    """Last completed session, used when the live MIS snapshot is unreachable."""
    quotes: dict[str, dict] = {}
    notes = ["即時行情讀不到，改顯示前一交易日收盤"]
    quote_date = ""
    try:
        rows = fetch_json("https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL")
        if rows:
            quote_date = roc_to_iso(str(rows[0].get("Date", "")))
        for row in rows or []:
            code = str(row.get("Code", "")).strip()
            close = parse_number(row.get("ClosingPrice"))
            change = parse_number(row.get("Change"))
            value = parse_number(row.get("TradeValue"))
            prev = close - change
            if not COMMON_CODE.match(code) or close <= 0 or prev <= 0 or value <= 0:
                continue
            high = parse_number(row.get("HighestPrice")) or close
            low = parse_number(row.get("LowestPrice")) or close
            open_price = parse_number(row.get("OpeningPrice"))
            quotes[code] = {
                "price": close,
                "prev": prev,
                "open": open_price if open_price > 0 else None,
                "high": max(high, close),
                "low": min(low, close) if low > 0 else close,
                "value": value,
            }
    except NETWORK_ERRORS as exc:
        notes.append(f"上市收盤讀不到：{exc}")
    try:
        otc_date, otc_rows = load_otc()
        if not quote_date:
            quote_date = otc_date
        for row in otc_rows:
            close = row["close"]
            prev = close / (1 + row["change_pct"] / 100) if row["change_pct"] != -100 else close
            if prev <= 0:
                continue
            quotes[row["code"]] = {
                "price": close,
                "prev": prev,
                "high": close,
                "low": close,
                "value": row["trade_value"],
            }
    except NETWORK_ERRORS as exc:
        notes.append(f"上櫃收盤讀不到：{exc}")
    if not quotes or not quote_date:
        raise RuntimeError("證交所即時行情讀不到，前一交易日收盤也讀不到")
    return quotes, quote_date, "收盤", notes


def load_baseline(before_iso: str) -> tuple[dict[str, float], str | None, list[str]]:
    """Per-stock trade value of the last session before `before_iso`."""
    values: dict[str, float] = {}
    notes = []
    base_date = None
    try:
        rows = fetch_json("https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL")
        listed_date = roc_to_iso(str(rows[0].get("Date", ""))) if rows else ""
        if listed_date and listed_date < before_iso:
            base_date = listed_date
            for row in rows:
                code = str(row.get("Code", "")).strip()
                value = parse_number(row.get("TradeValue"))
                if COMMON_CODE.match(code) and value > 0:
                    values[code] = value
    except NETWORK_ERRORS as exc:
        notes.append(f"上市前一日資料（開放平台）讀不到：{exc}")
    if base_date is None:
        start = date.fromisoformat(before_iso) - timedelta(days=1)
        for day in recent_days(8, start):
            try:
                base_date, rows = load_listed(day)
                values = {row["code"]: row["trade_value"] for row in rows}
                break
            except NETWORK_ERRORS:
                continue
    if base_date is None:
        notes.append("讀不到前一交易日成交資料，無法比較族群資金比重變化")
        return {}, None, notes
    otc_values = None
    try:
        otc_date, otc_rows = load_otc()
        if otc_date == base_date:
            otc_values = {row["code"]: row["trade_value"] for row in otc_rows}
    except NETWORK_ERRORS:
        pass
    if otc_values is None:
        try:
            otc_date, by_day = load_otc_values(date.fromisoformat(base_date))
            if otc_date == base_date:
                otc_values = by_day
        except NETWORK_ERRORS:
            pass
    if otc_values is None:
        notes.append("櫃買中心暫時沒有回應，族群比重變化只用上市股票計算")
    else:
        values.update(otc_values)
    return values, base_date, notes


def load_otc_session(day: date) -> tuple[str, dict[str, float], dict[str, float]]:
    """OTC trade value and close for one past session."""
    url = (
        "https://www.tpex.org.tw/www/zh-tw/afterTrading/dailyQuotes"
        f"?date={day.year:04d}%2F{day.month:02d}%2F{day.day:02d}&response=json"
    )
    payload = fetch_json(url, timeout=40)
    table = (payload.get("tables") or [{}])[0]
    fields = table.get("fields") or []
    if "代號" not in fields or "成交金額(元)" not in fields or "收盤" not in fields:
        raise RuntimeError("櫃買回應裡沒有收盤或成交金額")
    code_at = fields.index("代號")
    value_at = fields.index("成交金額(元)")
    close_at = fields.index("收盤")
    values, closes = {}, {}
    for raw in table.get("data") or []:
        code = str(raw[code_at]).strip()
        value = parse_number(raw[value_at])
        close = parse_number(raw[close_at])
        if COMMON_CODE.match(code) and value > 0 and close > 0:
            values[code] = value
            closes[code] = close
    if not values or not table.get("date"):
        raise RuntimeError("櫃買這天沒有資料")
    return roc_to_iso(str(table["date"])), values, closes


def load_session(day: date) -> dict | None:
    """Completed session trade values and closes. Past days are cached on disk."""
    SESSION_CACHE.mkdir(parents=True, exist_ok=True)
    path = SESSION_CACHE / f"{day.isoformat()}.json"
    if path.exists():
        try:
            cached = json.loads(path.read_text(encoding="utf-8"))
            if cached.get("values") and cached.get("date"):
                return cached
        except (OSError, ValueError):
            pass
    try:
        listed_date, listed_rows = load_listed(day)
    except NETWORK_ERRORS:
        return None
    if listed_date != day.isoformat():
        return None
    values = {row["code"]: row["trade_value"] for row in listed_rows}
    closes = {row["code"]: row["close"] for row in listed_rows}
    otc_ok = False
    try:
        otc_date, otc_values, otc_closes = load_otc_session(day)
        if otc_date == listed_date:
            values.update(otc_values)
            closes.update(otc_closes)
            otc_ok = True
    except NETWORK_ERRORS:
        pass
    session = {"date": listed_date, "values": values, "closes": closes}
    if otc_ok:
        try:
            path.write_text(json.dumps(session), encoding="utf-8")
        except OSError:
            pass
    return session


def load_history(before_iso: str, count: int = 10) -> list[dict]:
    """Up to `count` completed sessions before `before_iso`, newest first."""
    start = date.fromisoformat(before_iso) - timedelta(days=1)
    candidates = [day for day in recent_days(22, start) if day.weekday() < 5][:16]
    found = []
    with ThreadPoolExecutor(max_workers=3) as pool:
        for session in pool.map(load_session, candidates):
            if session and session["date"] < before_iso:
                found.append(session)
    found.sort(key=lambda item: item["date"], reverse=True)
    unique = []
    seen = set()
    for session in found:
        if session["date"] in seen:
            continue
        seen.add(session["date"])
        unique.append(session)
        if len(unique) >= count:
            break
    return unique


MARGIN_CACHE = Path(__file__).resolve().parent / ".cache" / "tw_margin"
FUTURES_CACHE = Path(__file__).resolve().parent / ".cache" / "tw_futures"
THEME_URL = "https://raw.githubusercontent.com/Sinotrade/shioaji-data/main/v1/tw/themes/themes.json"


def load_listed_margin(day: date) -> tuple[str, dict[str, dict]]:
    url = (
        "https://www.twse.com.tw/exchangeReport/MI_MARGN"
        f"?response=json&date={iso_compact(day)}&selectType=ALL"
    )
    payload = fetch_json(url)
    if payload.get("stat") != "OK":
        raise RuntimeError(payload.get("stat") or "上市融資尚未公布")
    table = None
    for item in payload.get("tables") or []:
        fields = item.get("fields") or []
        if "代號" in fields and "今日餘額" in fields:
            table = item
            break
    if not table:
        raise RuntimeError("上市融資回應裡沒有個股餘額")
    found = {}
    for raw in table.get("data") or []:
        code = str(raw[0]).strip()
        if not COMMON_CODE.match(code) or len(raw) < 7:
            continue
        previous = parse_number(raw[5])
        balance = parse_number(raw[6])
        found[code] = {
            "name": str(raw[1]).strip(),
            "market": "上市",
            "prev": previous,
            "balance": balance,
            "change": balance - previous,
        }
    if not found:
        raise RuntimeError("上市融資沒有普通股資料")
    return compact_to_iso(payload.get("date") or iso_compact(day)), found


def load_otc_margin(day: date) -> tuple[str, dict[str, dict]]:
    url = (
        "https://www.tpex.org.tw/web/stock/margin_trading/margin_balance/margin_bal_result.php"
        f"?l=zh-tw&o=json&d={iso_to_roc_slash(day)}"
    )
    payload = fetch_json(url)
    table = None
    for item in payload.get("tables") or []:
        fields = [str(field) for field in item.get("fields") or []]
        if any("資餘額" in field for field in fields) and item.get("data"):
            table = item
            break
    if not table:
        raise RuntimeError("上櫃融資尚未公布")
    fields = [str(field) for field in table.get("fields") or []]
    if len(fields) < 7 or "資餘額" not in fields[6]:
        raise RuntimeError("上櫃融資欄位和預期不同")
    found = {}
    for raw in table.get("data") or []:
        code = str(raw[0]).strip()
        if not COMMON_CODE.match(code) or len(raw) < 7:
            continue
        previous = parse_number(raw[2])
        balance = parse_number(raw[6])
        found[code] = {
            "name": str(raw[1]).strip(),
            "market": "上櫃",
            "prev": previous,
            "balance": balance,
            "change": balance - previous,
        }
    if not found:
        raise RuntimeError("上櫃融資沒有普通股資料")
    stamp = str(table.get("date") or payload.get("date") or iso_to_roc_slash(day))
    margin_date = roc_to_iso(stamp) if "/" in stamp or (stamp.isdigit() and len(stamp) == 7) else compact_to_iso(stamp)
    return margin_date, found


def load_margin_day(day: date) -> dict | None:
    """One session of listed and OTC margin balances, in lots. Past days stay on disk."""
    MARGIN_CACHE.mkdir(parents=True, exist_ok=True)
    path = MARGIN_CACHE / f"{day.isoformat()}.json"
    if path.exists():
        try:
            cached = json.loads(path.read_text(encoding="utf-8"))
            if cached.get("date") == day.isoformat() and cached.get("rows"):
                return cached
        except (OSError, ValueError):
            pass
    try:
        listed_date, listed = load_listed_margin(day)
    except NETWORK_ERRORS:
        return None
    if listed_date != day.isoformat():
        return None
    rows = dict(listed)
    otc_ok = False
    try:
        otc_date, otc = load_otc_margin(day)
        if otc_date == listed_date:
            rows.update(otc)
            otc_ok = True
    except NETWORK_ERRORS:
        pass
    payload = {"date": listed_date, "rows": rows, "otc": otc_ok}
    if otc_ok:
        try:
            path.write_text(json.dumps(payload), encoding="utf-8")
        except OSError:
            pass
    return payload


def latest_margin_day(start: date | None = None) -> dict | None:
    day = start or datetime.now(TW_TZ).date()
    for candidate in recent_days(10, day):
        if candidate.weekday() >= 5:
            continue
        payload = load_margin_day(candidate)
        if payload:
            return payload
    return None


def load_margin_history(before_iso: str, count: int = 20) -> list[dict]:
    start = date.fromisoformat(before_iso) - timedelta(days=1)
    found = []
    for candidate in recent_days(36, start):
        if candidate.weekday() >= 5:
            continue
        payload = load_margin_day(candidate)
        if payload and payload["date"] < before_iso:
            found.append(payload)
        if len(found) >= count:
            break
    return found


def _futures_pick(rows: list[dict], contract: str) -> dict | None:
    for row in rows:
        if row.get("ContractCode") == contract and row.get("Item") == "外資及陸資":
            return {
                "net_oi": int(parse_number(row.get("OpenInterest(Net)"))),
                "trade_net": int(parse_number(row.get("TradingVolume(Net)"))),
            }
    return None


def load_index_quote() -> dict:
    payload = fetch_json(MIS_URL + "tse_t00.tw", timeout=8)
    item = (payload.get("msgArray") or [{}])[0]
    prev = parse_number(item.get("y"))
    price = _mis_price(item)
    open_price = parse_number(item.get("o"))
    if prev <= 0 or price <= 0:
        raise RuntimeError("加權指數讀不到")
    stamp = str(item.get("d") or "")
    return {
        "date": compact_to_iso(stamp) if len(stamp) == 8 else stamp,
        "time": str(item.get("t") or ""),
        "prev": prev,
        "open": open_price if open_price > 0 else None,
        "high": parse_number(item.get("h")) or price,
        "low": parse_number(item.get("l")) or price,
        "price": price,
    }


def _post_text(url: str, fields: dict, timeout: float = 30) -> str:
    body = urllib.parse.urlencode(fields).encode()
    request = urllib.request.Request(
        url,
        data=body,
        headers={"User-Agent": "Mozilla/5.0 (flowdesk)", "Content-Type": "application/x-www-form-urlencoded"},
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read().decode("utf-8", "ignore")


def load_night_tx(day: date) -> dict | None:
    """Front-month TX night session attributed to this trading day."""
    html = _post_text(
        "https://www.taifex.com.tw/cht/3/futDailyMarketReport",
        {
            "queryType": "2",
            "marketCode": "1",
            "commodity_id": "TX",
            "queryDate": f"{day.year}/{day.month:02d}/{day.day:02d}",
        },
    )
    text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html))
    if "盤後交易時段行情" not in text:
        return None
    match = re.search(
        r"TX\s+(\d{6})\s+([0-9,]+)\s+([0-9,]+)\s+([0-9,]+)\s+([0-9,]+)\s+\S*?(-?[0-9,.]+)\s+\S*?(-?[0-9.]+)%",
        text,
    )
    if not match:
        return None
    last = parse_number(match.group(5))
    if last <= 0:
        return None
    return {
        "date": day.isoformat(),
        "month": match.group(1),
        "open": parse_number(match.group(2)),
        "last": last,
        "change": parse_number(match.group(6)),
        "change_pct": parse_number(match.group(7)),
    }


def latest_night_tx(start: date | None = None) -> dict | None:
    day = start or datetime.now(TW_TZ).date()
    for candidate in recent_days(8, day):
        if candidate.weekday() >= 5:
            continue
        try:
            row = load_night_tx(candidate)
        except NETWORK_ERRORS:
            row = None
        if row:
            return row
    return None


def load_index_range() -> dict:
    """One-day move from the last 20 sessions of the TAIEX. About two thirds of days fall inside it."""
    url = "https://query1.finance.yahoo.com/v8/finance/chart/%5ETWII?range=3mo&interval=1d"
    result = fetch_json(url, timeout=15)["chart"]["result"][0]
    closes = [price for price in result["indicators"]["quote"][0]["close"] if price]
    returns = [(closes[i] / closes[i - 1] - 1) * 100 for i in range(1, len(closes)) if closes[i - 1] > 0]
    sample = returns[-20:]
    if len(sample) < 10:
        raise RuntimeError("加權指數歷史不夠，算不出當日區間")
    sigma = pstdev(sample)
    return {"days": len(sample), "sigma_pct": round(sigma, 2)}


def load_futures() -> dict:
    """Foreign net open interest for TX and electronics futures. OpenAPI returns the latest session."""
    rows = fetch_json(
        "https://openapi.taifex.com.tw/v1/MarketDataOfMajorInstitutionalTradersDetailsOfFuturesContractsBytheDate",
        timeout=30,
    )
    if not isinstance(rows, list) or not rows:
        raise RuntimeError("期貨法人資料是空的")
    stamp = str(rows[0].get("Date") or "")
    futures_date = compact_to_iso(stamp)
    tx = _futures_pick(rows, "臺股期貨")
    electronics = _futures_pick(rows, "電子期貨")
    if not tx or not electronics:
        raise RuntimeError("期貨法人資料裡沒有台指期或電子期貨")
    FUTURES_CACHE.mkdir(parents=True, exist_ok=True)
    path = FUTURES_CACHE / f"{futures_date}.json"
    snapshot = {"date": futures_date, "tx": tx, "electronics": electronics}
    try:
        path.write_text(json.dumps(snapshot), encoding="utf-8")
    except OSError:
        pass
    previous = None
    for cached in sorted(FUTURES_CACHE.glob("*.json"), reverse=True):
        if cached.stem >= futures_date:
            continue
        try:
            previous = json.loads(cached.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            previous = None
        break
    if previous:
        for key in ("tx", "electronics"):
            before = (previous.get(key) or {}).get("net_oi")
            if before is not None:
                snapshot[key]["oi_change"] = snapshot[key]["net_oi"] - int(before)
                snapshot[key]["prev_date"] = previous.get("date")
    return snapshot


def load_themes() -> dict:
    """Concept themes with member stock codes. One stock may belong to several themes."""
    payload = fetch_json(THEME_URL, timeout=30)
    if not isinstance(payload, list) or not payload:
        raise RuntimeError("主題清單是空的")
    themes = []
    as_of = ""
    for item in payload:
        if not isinstance(item, dict) or item.get("kind") != "theme":
            continue
        stage_names = {
            str(stage.get("id")): str(stage.get("name") or "")
            for stage in item.get("stages") or []
            if isinstance(stage, dict) and stage.get("id")
        }
        members: dict[str, str] = {}
        for member in item.get("members") or []:
            if not isinstance(member, dict):
                continue
            code = str(member.get("id") or "").split(".")[-1].strip()
            if not COMMON_CODE.match(code) or code in members:
                continue
            members[code] = stage_names.get(str(member.get("stage") or ""), "")
        if len(members) < 2:
            continue
        stamp = str(item.get("as_of") or "")
        if stamp > as_of:
            as_of = stamp
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        themes.append({"id": str(item.get("id") or name), "name": name, "members": members})
    if not themes:
        raise RuntimeError("主題清單裡沒有可用的題材")
    return {"as_of": as_of, "themes": themes}


def load_twii_closes() -> list[dict]:
    """Daily TAIEX closes, oldest first."""
    url = "https://query1.finance.yahoo.com/v8/finance/chart/%5ETWII?range=1y&interval=1d"
    result = fetch_json(url, timeout=15)["chart"]["result"][0]
    quote = result["indicators"]["quote"][0]
    rows = []
    for stamp, close in zip(result["timestamp"], quote["close"]):
        if close is None:
            continue
        day = datetime.fromtimestamp(stamp, TW_TZ).date().isoformat()
        rows.append({"date": day, "close": float(close)})
    if len(rows) < 60:
        raise RuntimeError("加權指數日線不夠，算不出均線")
    return rows


def load_otc_closes() -> list[dict]:
    """Daily TPEx index closes, oldest first."""
    today = datetime.now(TW_TZ).date()
    rows = []
    seen = set()
    for back in range(8, -1, -1):
        month = today.month - back
        year = today.year
        while month <= 0:
            month += 12
            year -= 1
        roc = f"{year - 1911}/{month:02d}/01"
        url = (
            "https://www.tpex.org.tw/web/stock/aftertrading/daily_trading_index/"
            f"st41_result.php?l=zh-tw&d={roc}&o=json"
        )
        payload = fetch_json(url, timeout=20)
        for table in payload.get("tables") or []:
            for item in table.get("data") or []:
                if not item:
                    continue
                day = roc_to_iso(str(item[0]))
                close = parse_number(item[4] if len(item) > 4 else 0)
                if day in seen or close <= 0:
                    continue
                seen.add(day)
                rows.append({"date": day, "close": close})
    rows.sort(key=lambda row: row["date"])
    if len(rows) < 60:
        raise RuntimeError("櫃買指數日線不夠，算不出均線")
    return rows
