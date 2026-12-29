"""Read-only JSON snapshot for an automated reader."""

from __future__ import annotations

import hashlib
import hmac
import os
import re
import threading
from datetime import datetime

from common import CACHE, NETWORK_ERRORS, TW_TZ
from tw_data import (
    fetch_mis_payload,
    get_companies,
    load_institutions,
    institution_snapshot,
    institution_notes,
    load_live_quotes,
)
from tw_screen import build_report, get_report
from tw_sectors import get_tw_sectors
from us_sectors import build_us_sectors, fetch_bars, get_us_sectors

TW_SYMBOL = re.compile(r"^[0-9]{4,6}[A-Z]?$")
US_SYMBOL = re.compile(r"^[A-Z][A-Z0-9.\-]{0,9}$")
DEFAULT_SYMBOLS = (
    "3026",
    "1301",
    "2356",
    "2330",
    "00685L",
    "MU",
    "SOXL",
    "DRAM",
    "BITU",
    "TSLA",
    "PLTR",
    "VTI",
    "RGTI",
    "OKLO",
    "GRAB",
    "IBIT",
)
TOKEN_QUERY_KEYS = {"token", "access_token", "api_token", "authorization", "bearer"}


def api_token() -> str:
    return os.environ.get("FLOWDESK_API_TOKEN", "")


def endpoint_enabled() -> bool:
    return bool(api_token())


def token_matches(provided: str, expected: str) -> bool:
    if not provided or not expected:
        return False
    left = hashlib.sha256(provided.encode("utf-8")).digest()
    right = hashlib.sha256(expected.encode("utf-8")).digest()
    return hmac.compare_digest(left, right)


def query_has_token(query: dict[str, list[str]]) -> bool:
    return any(key.lower() in TOKEN_QUERY_KEYS for key in query)


def bearer_from_header(header: str | None) -> str:
    text = (header or "").strip()
    if text.lower().startswith("bearer "):
        return text[7:].strip()
    return ""


def parse_symbols(raw: str | None) -> list[str]:
    if not raw:
        return list(DEFAULT_SYMBOLS)
    found = []
    seen = set()
    for part in raw.split(","):
        symbol = part.strip().upper()
        if not symbol or symbol in seen:
            continue
        if not (TW_SYMBOL.match(symbol) or US_SYMBOL.match(symbol)):
            raise ValueError("symbol format is not supported")
        seen.add(symbol)
        found.append(symbol)
        if len(found) > 24:
            raise ValueError("at most 24 symbols")
    return found


def _tw_channel(code: str, companies: dict[str, dict]) -> str | None:
    info = companies.get(code)
    if info:
        return f"{info['ex']}_{code}.tw"
    if TW_SYMBOL.match(code):
        return f"tse_{code}.tw"
    return None


def _lookup_tw(code: str, companies: dict[str, dict], live_quotes: dict[str, dict], institutions: dict[str, dict], screen_rows: dict[str, dict], inst_date_for_lookup: str = "", inst_snapshot: dict | None = None) -> dict:
    channel = _tw_channel(code, companies)
    if not channel:
        return {"symbol": code, "available": False, "reason": "代號格式不支援"}
    quote = live_quotes.get(code)
    source = "live"
    if not quote:
        try:
            payload = CACHE.get(f"mis:{channel}", 20, lambda: fetch_mis_payload(channel))
            item = (payload.get("msgArray") or [{}])[0]
            price = float(str(item.get("z") or "0").replace(",", "") or 0) or float(str(item.get("y") or "0").replace(",", "") or 0)
            prev = float(str(item.get("y") or "0").replace(",", "") or 0)
            if price > 0 and prev > 0:
                volume = float(str(item.get("v") or "0").replace(",", "") or 0)
                quote = {
                    "price": price,
                    "prev": prev,
                    "open": float(str(item.get("o") or "0").replace(",", "") or 0) or None,
                    "high": float(str(item.get("h") or "0").replace(",", "") or 0) or price,
                    "low": float(str(item.get("l") or "0").replace(",", "") or 0) or price,
                    "value": volume * 1000 * price,
                    "name": str(item.get("n") or "").strip(),
                    "date": str(item.get("d") or ""),
                    "time": str(item.get("t") or ""),
                }
        except NETWORK_ERRORS:
            quote = None
        source = "live-lookup"
    if not quote:
        close = screen_rows.get(code)
        if close:
            quote = {
                "price": close.get("close"),
                "prev": None,
                "value": close.get("trade_value"),
                "name": close.get("name"),
            }
            source = "close"
    inst = institutions.get(code)
    info = companies.get(code) or {}
    market_ok = True
    if inst_date_for_lookup:
        state = inst_snapshot or institution_snapshot(inst_date_for_lookup)
        market_ok = state["listed_ok"] if (info.get("ex") == "tse" or channel.startswith("tse_")) else state["otc_ok"]
        if not market_ok:
            inst = None
    if not quote and not inst:
        return {
            "symbol": code,
            "market": "tw",
            "available": False,
            "reason": "現有資料來源沒有這檔的行情或法人資料",
        }
    change_pct = None
    if quote and quote.get("price") and quote.get("prev"):
        change_pct = round((quote["price"] / quote["prev"] - 1) * 100, 2)
    return {
        "symbol": code,
        "market": "tw",
        "available": True,
        "name": (quote or {}).get("name") or info.get("name") or code,
        "exchange": info.get("market") or ("上市" if channel.startswith("tse_") else "上櫃"),
        "industry": info.get("industry"),
        "quote_source": source if quote else None,
        "price": None if not quote else quote.get("price"),
        "change_pct": change_pct,
        "trade_value": None if not quote else quote.get("value"),
        "trade_value_unit": "TWD",
        "institutions": None
        if not inst
        else {
            "foreign_shares": inst.get("foreign_shares"),
            "trust_shares": inst.get("trust_shares"),
            "dealer_shares": inst.get("dealer_shares"),
            "inst_shares": inst.get("inst_shares"),
            "unit": "shares",
        },
        "institutions_available": bool(inst),
    }


def _lookup_us(symbol: str) -> dict:
    try:
        data = CACHE.get(f"yahoo:{symbol}", 120, lambda: fetch_bars(symbol))
    except NETWORK_ERRORS as exc:
        return {"symbol": symbol, "market": "us", "available": False, "reason": f"Yahoo Finance 讀不到（{exc}）"}
    bars = data.get("bars") or []
    if not bars:
        return {"symbol": symbol, "market": "us", "available": False, "reason": "Yahoo Finance 沒有這檔的日線"}
    last = bars[-1]
    prev = bars[-2][3] if len(bars) > 1 else None
    close = last[3]
    change_pct = round((close / prev - 1) * 100, 2) if prev else None
    return {
        "symbol": symbol,
        "market": "us",
        "available": True,
        "name": data.get("name") or symbol,
        "price": round(close, 4),
        "change_pct": change_pct,
        "volume": last[4],
        "price_unit": "USD",
        "volume_unit": "shares",
    }


def _sector_summary(rows: list[dict], kind: str) -> list[dict]:
    packed = []
    for row in rows:
        if kind == "tw":
            packed.append(
                {
                    "name": row.get("name"),
                    "share": row.get("share"),
                    "share_delta": row.get("share_delta"),
                    "change_pct": row.get("change_pct"),
                    "value": row.get("value"),
                    "signal": row.get("signal"),
                    "count": row.get("count"),
                }
            )
        else:
            packed.append(
                {
                    "symbol": row.get("symbol"),
                    "label": row.get("label"),
                    "cmf5": row.get("cmf5"),
                    "ret5": row.get("ret5"),
                    "share": row.get("share"),
                    "signal": row.get("signal"),
                }
            )
    return packed


_INFLIGHT: set[str] = set()
_INFLIGHT_LOCK = threading.Lock()


def _cached_or_loading(key: str, ttl: float, build, loading: dict) -> dict:
    fresh = CACHE._fresh(key, ttl)
    if fresh:
        return fresh[1]

    def _run():
        try:
            CACHE.get(key, ttl, build)
        except Exception as exc:
            print(f"[data] background {key} failed: {exc}")
        finally:
            with _INFLIGHT_LOCK:
                _INFLIGHT.discard(key)

    with _INFLIGHT_LOCK:
        start = key not in _INFLIGHT
        if start:
            _INFLIGHT.add(key)
    if start:
        threading.Thread(target=_run, daemon=True).start()
    return loading


def build_data_snapshot(symbols: list[str]) -> dict:
    tw = get_tw_sectors()
    us = _cached_or_loading("us:sectors", 300, build_us_sectors, {"status": "loading", "sectors": [], "fine": [], "last_day": ""})
    screen = _cached_or_loading("tw:screen", 180, build_report, {"status": "loading", "quote_date": "", "inst_date": "", "generated_at": ""})
    companies, _notes = get_companies()
    live_quotes = {}
    cached_quotes = CACHE._fresh("tw:live-quotes", 45)
    if cached_quotes:
        live_quotes = cached_quotes[1][0]
    inst_date = screen.get("inst_date") or screen.get("quote_date")
    institutions = {}
    inst_notes = []
    inst_snapshot = None
    if inst_date:
        load_institutions(inst_date)
        inst_snapshot = institution_snapshot(inst_date)
        institutions = dict(inst_snapshot.get("flows") or {})
        inst_notes = institution_notes(inst_snapshot)
    screen_rows = {}
    for key in ("suitable", "hot", "streaks", "caution"):
        for row in screen.get(key) or []:
            screen_rows[row["code"]] = row

    lookups = {}
    for symbol in symbols:
        if tw.get("status") == "loading" and not live_quotes:
            lookups[symbol] = {"symbol": symbol, "available": False, "reason": "行情還在讀取"}
        elif TW_SYMBOL.match(symbol) or symbol[:1].isdigit():
            lookups[symbol] = _lookup_tw(symbol, companies, live_quotes, institutions, screen_rows, inst_date or "", inst_snapshot)
        elif US_SYMBOL.match(symbol):
            lookups[symbol] = _lookup_us(symbol)
        else:
            lookups[symbol] = {"symbol": symbol, "available": False, "reason": "代號格式不支援"}

    coverage = tw.get("coverage") or {}
    if coverage.get("otc_missing"):
        quality = "otc_missing"
    elif coverage.get("listed_missing"):
        quality = "listed_missing"
    elif tw.get("status") == "loading":
        quality = "loading"
    elif tw.get("status") == "error":
        quality = "error"
    elif tw.get("stale"):
        quality = "stale"
    elif tw.get("rankings_provisional"):
        quality = "provisional"
    elif tw.get("rankings_valid"):
        quality = "ok"
    else:
        quality = "low_coverage"
    return {
        "generated_at": datetime.now(TW_TZ).strftime("%Y-%m-%d %H:%M:%S"),
        "timezone": "Asia/Taipei",
        "units": {
            "tw_trade_value": "TWD, estimated as MIS accumulated lots × 1000 × last price during the session",
            "tw_share": "percent of compared turnover",
            "tw_share_delta": "percentage points",
            "tw_institution": "shares",
            "us_cmf": "Chaikin Money Flow, -1 to +1, a close-location × volume proxy, not measured cash flow",
            "us_return": "percent",
        },
        "quality": {
            "status": quality,
            "tw_rankings_valid": bool(tw.get("rankings_valid")),
            "tw_stale": bool(tw.get("stale")),
            "tw_stale_generated_at": tw.get("stale_generated_at"),
            "tw_coverage": coverage,
            "tw_status": tw.get("status") or "ready",
            "tw_progress": tw.get("progress") or {},
            "tw_missing_large": tw.get("missing_large") or [],
            "tw_rankings_provisional": bool(tw.get("rankings_provisional")),
            "notes": list(tw.get("notes") or []) + inst_notes,
        },
        "tw_sectors": {
            "quote_date": tw.get("quote_date"),
            "quote_time": tw.get("quote_time"),
            "updated_at": tw.get("generated_at"),
            "live": tw.get("live"),
            "total_value": tw.get("total_value") if tw.get("rankings_valid") else None,
            "up": tw.get("up") if tw.get("rankings_valid") else None,
            "down": tw.get("down") if tw.get("rankings_valid") else None,
            "themes": _sector_summary(tw.get("themes") or [], "tw"),
            "industries": _sector_summary(tw.get("sectors") or [], "tw"),
            "theme_as_of": tw.get("theme_as_of"),
        },
        "us_sectors": {
            "last_day": us.get("last_day"),
            "updated_at": us.get("generated_at"),
            "live": us.get("live"),
            "sectors": _sector_summary(us.get("sectors") or [], "us"),
            "fine": _sector_summary(us.get("fine") or [], "us"),
        },
        "tw_institutions": {
            "quote_date": screen.get("quote_date"),
            "inst_date": screen.get("inst_date"),
            "updated_at": screen.get("generated_at"),
            "mode": screen.get("mode"),
            "available": bool(institutions),
        },
        "symbols": lookups,
    }
