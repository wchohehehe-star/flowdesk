"""Load or build the US mid/long-term screen. The home page does not import this work."""

from __future__ import annotations

import json
import os
import threading
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

from hold_rules import evaluate
from hold_sec import (
    build_metrics,
    fetch_prices,
    load_exchange_tickers,
    load_facts,
    load_public_float,
    load_submissions,
    price_stats,
)

TW = timezone(timedelta(hours=8))
SCHEMA = 1
MAX_BYTES = 6 * 1024 * 1024
DEFAULT_URL = "https://raw.githubusercontent.com/wchohehehe-star/flowdesk/data/hold_screen.json"
SANITY = ("PLTR", "SMR", "QNTM", "OKLO", "RGTI", "MU", "TSLA", "GRAB")
_LOCK = threading.Lock()
_MEM: dict | None = None
_MEM_AT = 0.0
_LOOKUP_LOCK = threading.Lock()
_LOOKUP_TIMES: list[float] = []


def snapshot_path() -> Path | None:
    raw = os.environ.get("FLOWDESK_HOLD_PATH", "").strip()
    return Path(raw) if raw else None


def validate_snapshot(payload: object, raw_size: int | None = None) -> tuple[bool, str]:
    if raw_size is not None and raw_size > MAX_BYTES:
        return False, "檔案太大"
    if not isinstance(payload, dict):
        return False, "不是物件"
    if payload.get("schema") != SCHEMA:
        return False, "格式不符"
    for key in ("generated_at", "universe", "lists", "companies", "coverage"):
        if key not in payload:
            return False, f"缺少 {key}"
    lists = payload.get("lists") or {}
    if not all(isinstance(lists.get(name), list) for name in ("pass", "near", "risk")):
        return False, "名單格式不符"
    if not isinstance(payload.get("companies"), dict) or len(payload["companies"]) < 20:
        return False, "公司資料太少"
    return True, ""


def parse_snapshot_bytes(raw: bytes) -> tuple[dict | None, str]:
    if len(raw) > MAX_BYTES:
        return None, "檔案太大"
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeError, ValueError):
        return None, "不是有效 JSON"
    ok, reason = validate_snapshot(payload, len(raw))
    return (payload, "") if ok else (None, reason)


def load_published() -> dict | None:
    global _MEM, _MEM_AT
    with _LOCK:
        if _MEM and time.time() - _MEM_AT < 300:
            return _MEM
    path = snapshot_path()
    raw = None
    if path and path.is_file():
        raw = path.read_bytes()
    elif os.environ.get("FLOWDESK_HOLD_DISABLE") != "1":
        url = os.environ.get("FLOWDESK_HOLD_URL", DEFAULT_URL)
        try:
            request = urllib.request.Request(url, headers={"User-Agent": "flowdesk-hold"})
            with urllib.request.urlopen(request, timeout=4) as response:
                raw = response.read(MAX_BYTES + 1)
        except Exception:
            raw = None
    if not raw:
        return None
    payload, _reason = parse_snapshot_bytes(raw)
    if payload:
        with _LOCK:
            _MEM = payload
            _MEM_AT = time.time()
    return payload


def public_payload(payload: dict) -> dict:
    lists = payload.get("lists") or {}
    return {
        "generated_at": payload.get("generated_at"),
        "universe": payload.get("universe"),
        "coverage": payload.get("coverage"),
        "test": payload.get("test") or {},
        "notes": payload.get("notes") or [],
        "counts": {name: len(lists.get(name) or []) for name in ("pass", "near", "risk", "dilution")},
        "lists": {
            name: [compact_row(payload["companies"].get(ticker) or {"ticker": ticker}) for ticker in (lists.get(name) or [])]
            for name in ("pass", "near", "risk", "dilution")
        },
    }


def compact_row(company: dict) -> dict:
    return {
        "ticker": company.get("ticker"),
        "name": company.get("name"),
        "sentence": company.get("sentence"),
        "revenue_ttm": company.get("revenue_ttm"),
        "revenue_yoy": company.get("revenue_yoy"),
        "ocf_ttm": company.get("ocf_ttm"),
        "fcf_ttm": company.get("fcf_ttm"),
        "bucket": company.get("bucket"),
    }


def get_hold_board() -> dict:
    payload = load_published()
    if not payload:
        return {
            "generated_at": datetime.now(TW).strftime("%Y-%m-%d %H:%M:%S"),
            "status": "missing",
            "error": "中長期選股資料還沒公布。這頁只讀事先算好的公開檔，不會在打開首頁時重算。",
            "lists": {"pass": [], "near": [], "risk": []},
            "counts": {"pass": 0, "near": 0, "risk": 0},
            "notes": ["資料檔尚未就緒。"],
        }
    board = public_payload(payload)
    board["status"] = "ready"
    return board


def lookup_ticker(ticker: str) -> dict:
    code = "".join(ch for ch in (ticker or "").upper() if ch.isalnum() or ch in {".", "-"})
    if not code or len(code) > 8:
        raise ValueError("請輸入美股代號")
    now = time.time()
    with _LOOKUP_LOCK:
        recent = [stamp for stamp in _LOOKUP_TIMES if now - stamp < 60]
        if len(recent) >= 20:
            raise ValueError("查詢太頻繁，請稍後再試")
        recent.append(now)
        _LOOKUP_TIMES[:] = recent
    payload = load_published()
    if payload and code in (payload.get("companies") or {}):
        company = dict(payload["companies"][code])
        company["from_snapshot"] = True
        return company
    tickers = {row["ticker"]: row for row in load_exchange_tickers()}
    info = tickers.get(code)
    if not info:
        raise ValueError("SEC 對照表裡沒有這個美股代號")
    asof = datetime.now(TW).date().isoformat()
    prices = fetch_prices(code, "5y")
    metrics = build_metrics(code, info["cik"], info["name"], asof, prices)
    result = evaluate(metrics)
    result["sources"] = metrics.get("sources") or []
    result["from_snapshot"] = False
    result["in_universe"] = False
    return result


def choose_universe(limit: int = 450) -> list[dict]:
    tickers = load_exchange_tickers()
    floats = load_public_float()
    ranked = []
    for row in tickers:
        value = floats.get(row["cik"])
        if value and value >= 2_000_000_000:
            ranked.append({**row, "public_float": value})
    ranked.sort(key=lambda r: r["public_float"], reverse=True)
    # Keep one share class per CIK, prefer the shorter ticker.
    seen = set()
    chosen = []
    for row in ranked:
        if row["cik"] in seen:
            continue
        seen.add(row["cik"])
        chosen.append(row)
        if len(chosen) >= limit:
            break
    return chosen


def build_snapshot(limit: int = 450) -> dict:
    asof = datetime.now(TW).date().isoformat()
    universe = choose_universe(limit)
    companies = {}
    lists = {"pass": [], "near": [], "risk": [], "dilution": []}
    coverage = {"requested": 0, "priced": 0, "facts": 0, "liquid": 0, "failed": 0}
    wanted = {row["ticker"]: row for row in universe}
    ticker_map = {row["ticker"]: row for row in load_exchange_tickers()}
    for code in SANITY:
        if code in ticker_map and code not in wanted:
            wanted[code] = ticker_map[code]
    for ticker, info in wanted.items():
        coverage["requested"] += 1
        try:
            prices = fetch_prices(ticker, "5y")
            stats = price_stats(prices)
            coverage["priced"] += 1
            facts = load_facts(info["cik"])
            submissions = load_submissions(info["cik"])
            coverage["facts"] += 1
            metrics = build_metrics(ticker, info["cik"], info["name"], asof, prices, facts, submissions)
            liquid = (stats.get("dollar_volume") or 0) >= 20_000_000 and (stats.get("price") or 0) >= 5
            in_universe = ticker in {row["ticker"] for row in universe} and liquid
            metrics["in_universe"] = in_universe
            if in_universe:
                coverage["liquid"] += 1
            result = evaluate(metrics)
            result["sources"] = metrics.get("sources") or []
            companies[ticker] = result
            if in_universe and result["bucket"] in lists:
                lists[result["bucket"]].append(ticker)
        except Exception:
            coverage["failed"] += 1
    for name in lists:
        lists[name].sort(key=lambda code: (companies.get(code) or {}).get("revenue_ttm") or 0, reverse=True)
    notes = [
        "這是美股第一版，台股下一步再做。",
        "名單是進一步查核用，不是買進訊號，也不預測報酬。",
        "原本規則只要求營收年增不是負的。年增至少 20% 只是額外篩選，不是通過條件。",
        "缺資料會標成資料不足，不會當成通過。",
        "範圍：SEC 公開流通市值較大、且近 20 日成交金額中位數至少 2,000 萬美元、股價至少 5 美元的大型與中型股。",
    ]
    return {
        "schema": SCHEMA,
        "generated_at": datetime.now(TW).strftime("%Y-%m-%d %H:%M:%S"),
        "asof": asof,
        "universe": {
            "market": "US",
            "label": "美股大型與中型流動股，約 300 到 500 檔",
            "count": coverage["liquid"],
        },
        "coverage": coverage,
        "lists": lists,
        "companies": companies,
        "notes": notes,
        "test": {},
    }
