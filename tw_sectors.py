"""Taiwan sector money flow: where today's trading value is moving, sector by sector."""

from __future__ import annotations

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

from common import CACHE, NETWORK_ERRORS, TW_TZ
from tw_data import (
    EXCLUDED_INDUSTRIES,
    get_companies,
    load_baseline,
    load_close_quotes,
    load_companies,
    load_inst_streaks,
    load_institutions,
    institution_snapshot,
    institution_notes,
    kept_institutions,
    retry_missing_institutions,
    set_institution_hook,
    latest_night_tx,
    load_futures,
    load_history,
    load_index_quote,
    load_index_range,
    load_live_quotes,
    load_official_close,
    start_official_otc_fetch,
    load_otc_closes,
    load_themes,
    load_twii_closes,
    missing_large_names,
    coverage_report,
    merge_same_day_close_quotes,
    kept_close_quotes,
)

SECTOR_LAST = Path(__file__).resolve().parent / ".cache" / "tw_sectors_last.json"
_REFRESH_LOCK = threading.Lock()
_REFRESHING = False
_BOARD_LOCK = threading.Lock()
_BOARD = {
    "status": "idle",
    "stage": "",
    "progress": {},
    "payload": None,
    "error": "",
    "started_at": "",
    "updated_at": "",
}

LIVE_TTL = 45
_LAST_BUILD: dict = {}
_POSITION_KEEP: dict = {"date": "", "position": None, "as_of": ""}
KEPT_BOARD_NOTE_PREFIX = "這次更新讀到的檔數比較少"
SESSION_OPEN_MINUTE = 9 * 60
SESSION_MINUTES = 270
SHIFT_THRESHOLD = 0.2
PICK_MIN_VALUE = 50_000_000
PICK_MIN_GAIN = 0.5
PICK_MAX_GAIN = 8.5
PICK_MIN_PRESSURE = 0.2
STOCKS_PER_SECTOR = 25


def session_state(quote_date: str, quote_time: str) -> tuple[float, bool]:
    """Fraction of the session elapsed, and whether the market is trading now."""
    now = datetime.now(TW_TZ)
    if quote_date != now.date().isoformat():
        return 1.0, False
    try:
        hour, minute = (int(part) for part in quote_time.split(":")[:2])
        minutes = hour * 60 + minute - SESSION_OPEN_MINUTE
    except ValueError:
        minutes = now.hour * 60 + now.minute - SESSION_OPEN_MINUTE
    progress = min(max(minutes / SESSION_MINUTES, 0.02), 1.0)
    now_minutes = now.hour * 60 + now.minute - SESSION_OPEN_MINUTE
    live = now.weekday() < 5 and 0 <= now_minutes <= SESSION_MINUTES + 5
    return progress, live


def close_location(high: float, low: float, price: float) -> float:
    """-1 when the price sits at the day's low, +1 at the high (buy pressure proxy)."""
    if high <= low:
        return 0.0
    return ((price - low) - (high - price)) / (high - low)


def market_temperature(up: int, down: int, avg_pressure: float, inflow_n: int, outflow_n: int) -> dict:
    breadth = (up / (up + down) * 100) if (up + down) else 50.0
    pressure_score = max(0.0, min(100.0, (avg_pressure + 100.0) / 2.0))
    sector_score = (inflow_n / (inflow_n + outflow_n) * 100) if (inflow_n + outflow_n) else 50.0
    score = round(breadth * 0.45 + pressure_score * 0.30 + sector_score * 0.25)
    if score >= 70:
        label, advice = "偏熱", "多頭強勢，順勢看主流但別過度追高"
    elif score >= 55:
        label, advice = "偏多", "氣氛不錯，適合從資金移入族群挑強勢股"
    elif score >= 45:
        label, advice = "中性", "族群輪動為主，精選量價配合個股"
    elif score >= 30:
        label, advice = "偏弱", "賣壓較重，少追高、縮小部位"
    else:
        label, advice = "偏冷", "大盤弱勢，建議先觀望"
    return {"score": score, "label": label, "advice": advice}


def _with_live_close(rows: list[dict], day: str, price: float) -> list[dict]:
    if not rows or price <= 0:
        return rows
    updated = [dict(row) for row in rows]
    if updated[-1]["date"] == day:
        updated[-1]["close"] = price
    elif updated[-1]["date"] < day:
        updated.append({"date": day, "close": price})
    return updated


def _line_view(rows: list[dict]) -> dict | None:
    if len(rows) < 60:
        return None
    closes = [row["close"] for row in rows]
    close = closes[-1]
    ma10 = sum(closes[-10:]) / 10
    ma20 = sum(closes[-20:]) / 20
    ma60 = sum(closes[-60:]) / 60
    return {
        "date": rows[-1]["date"],
        "close": round(close, 2),
        "ma10": round(ma10, 2),
        "ma20": round(ma20, 2),
        "ma60": round(ma60, 2),
        "vs10": round((close / ma10 - 1) * 100, 2),
        "vs20": round((close / ma20 - 1) * 100, 2),
        "vs60": round((close / ma60 - 1) * 100, 2),
    }


def market_position(tw_rows: list[dict], otc_rows: list[dict] | None) -> dict:
    """Holding level from the weighted index and the OTC index versus 10, 20, and 60 day averages."""
    tw = _line_view(tw_rows)
    otc = _line_view(otc_rows or [])
    if not tw:
        return {"level": "資料不足", "reason": "加權指數日線還不夠判斷十日線、月線和季線。", "tw": tw, "otc": otc}

    tw_above10 = tw["vs10"] > 0
    tw_firm10 = tw["vs10"] >= 1
    tw_above20 = tw["vs20"] >= 0
    tw_above60 = tw["vs60"] >= 0
    otc_above10 = bool(otc and otc["vs10"] >= 0.3)
    otc_above20 = bool(otc and otc["vs20"] >= 0)
    otc_above60 = bool(otc and otc["vs60"] >= 0)

    if tw["vs20"] <= -7 and tw["vs10"] < 0:
        level = "三成以下"
        reason = "加權指數遠在十日線和月線之下，先把水位收到三成以下。"
    elif (not tw_above60 and not tw_above10) or (tw["vs20"] <= -3 and not tw_above10):
        level = "三成"
        reason = "加權指數跌破季線或明顯跌破月線，而且還在十日線下，水位收到三成。"
    elif tw_above10 and tw_above20 and tw_above60 and otc_above10 and otc_above20 and otc_above60:
        level = "八成"
        reason = "加權指數和櫃買指數都站上十日線、月線和季線，水位可以放到八成。"
    elif tw_firm10 and otc_above10:
        level = "五成"
        reason = "加權指數站穩十日線，櫃買指數也站上十日線，水位回到五成。季線還在上面時，先不到八成。"
    elif tw_above10 and not otc_above10:
        level = "三成到五成"
        reason = "加權指數站上十日線，櫃買指數還沒站穩，水位先放在三成到五成之間。"
    elif tw_above10 and tw["vs10"] < 1 and not tw_above20:
        level = "三成"
        reason = "加權指數只剛站上十日線，月線還沒站回，水位先維持三成。"
    elif not tw_above10 and tw_above60:
        level = "五成"
        reason = "加權指數跌破十日線，但季線還在，水位先降到五成。"
    elif tw_above10:
        level = "五成"
        reason = "加權指數還在十日線上，水位維持五成。"
    else:
        level = "三成"
        reason = "加權指數還在十日線下，水位先維持三成。"

    parts = [
        f"加權 {tw['close']}，離十日線 {tw['vs10']:+.1f}%、月線 {tw['vs20']:+.1f}%、季線 {tw['vs60']:+.1f}%"
    ]
    if otc:
        parts.append(
            f"櫃買 {otc['close']}，離十日線 {otc['vs10']:+.1f}%、月線 {otc['vs20']:+.1f}%、季線 {otc['vs60']:+.1f}%"
        )
    else:
        parts.append("櫃買指數這次沒讀到，水位先只看加權指數")
    return {
        "level": level,
        "reason": reason,
        "detail": "。".join(parts) + "。",
        "tw": tw,
        "otc": otc,
    }


def _live_index() -> dict | None:
    try:
        return CACHE.get("tw:index", 45, load_index_quote)
    except NETWORK_ERRORS:
        return None


def unique_notes(notes: list[str] | None) -> list[str]:
    seen = set()
    found = []
    for note in notes or []:
        text = str(note)
        if text in seen:
            continue
        seen.add(text)
        found.append(note)
    return found


def _institution_note(note: str) -> bool:
    text = str(note)
    return (
        "法人資料" in text
        or "上市法人" in text
        or "上櫃法人" in text
        or text.startswith("法人資料不完整")
    )


def _tag_quote_sources(quotes: dict[str, dict], coverage: dict, companies: dict[str, dict]) -> dict[str, dict]:
    tagged = {}
    otc_source = (coverage or {}).get("otc_source")
    listed_official = bool((coverage or {}).get("listed_date")) or str((coverage or {}).get("source") or "").startswith("official")
    for code, quote in (quotes or {}).items():
        item = dict(quote)
        if item.get("source"):
            tagged[code] = item
            continue
        if companies.get(code, {}).get("ex") == "otc":
            item["source"] = "official_close" if otc_source == "official_close" else "mis"
        else:
            item["source"] = "official_close" if listed_official else "mis"
        tagged[code] = item
    return tagged


def _keep_position(position: dict, as_of: str) -> dict:
    kept = dict(position)
    stamp = kept.get("as_of") or as_of
    kept["as_of"] = stamp
    kept["kept"] = True
    label = f"持股水位沿用 {stamp} 的結果，這次指數沒讀到。"
    detail = kept.get("detail") or ""
    if label not in detail:
        kept["detail"] = f"{detail} {label}".strip()
    return kept


def _remember_position(quote_date: str, position: dict | None, as_of: str) -> None:
    if not quote_date or not position:
        return
    stored = dict(position)
    stored["as_of"] = stored.get("as_of") or as_of
    _POSITION_KEEP["date"] = quote_date
    _POSITION_KEEP["position"] = stored
    _POSITION_KEEP["as_of"] = stored["as_of"]


def _kept_position(quote_date: str) -> dict | None:
    if _POSITION_KEEP.get("date") == quote_date and _POSITION_KEEP.get("position"):
        return dict(_POSITION_KEEP["position"])
    return None


def pending_position() -> dict:
    return {"status": "loading", "level": "讀取中", "reason": "持股水位讀取中。", "detail": ""}


def failed_position(reason: str) -> dict:
    return {"status": "error", "level": "暫時讀不到", "reason": reason, "detail": ""}


def pending_futures() -> dict:
    return {"status": "loading", "reason": "期貨法人資料讀取中。"}


def failed_futures(reason: str) -> dict:
    return {"status": "error", "reason": reason}


def pending_session() -> dict:
    return {"status": "loading", "reason": "開盤前後資料讀取中。"}


def failed_session(reason: str) -> dict:
    return {"status": "error", "reason": reason}


def _section_ready(value: dict | None) -> bool:
    return bool(value) and value.get("status") not in {"loading", "error"}


def _position_or_note(notes: list[str], live_index: dict | None, quote_date: str = "") -> dict | None:
    try:
        tw_rows = CACHE.get("tw:twii-closes", 6 * 3600, load_twii_closes)
    except NETWORK_ERRORS as exc:
        notes.append(f"加權指數日線暫時讀不到，持股水位先不算（{exc}）")
        return None
    if live_index and live_index.get("date") and live_index.get("price"):
        tw_rows = _with_live_close(tw_rows, live_index["date"], live_index["price"])
    try:
        otc_rows = CACHE.get("tw:otc-closes", 6 * 3600, load_otc_closes)
    except NETWORK_ERRORS as exc:
        notes.append(f"櫃買指數日線暫時讀不到，持股水位先只看加權指數（{exc}）")
        otc_rows = None
    position = market_position(tw_rows, otc_rows)
    if not position:
        return None
    position["status"] = "ready"
    position["as_of"] = datetime.now(TW_TZ).strftime("%Y-%m-%d %H:%M:%S")
    tw_date = (tw_rows[-1]["date"] if tw_rows else "") or ""
    otc_date = (otc_rows[-1]["date"] if otc_rows else "") or ""
    position["data_date"] = tw_date
    position["otc_data_date"] = otc_date or None
    stale = bool(quote_date and tw_date and tw_date < quote_date)
    if stale or (quote_date and otc_date and otc_date < quote_date):
        label = f"指數資料日 {tw_date}"
        if otc_date:
            label += f"，櫃買指數資料日 {otc_date}"
        position["detail"] = ((position.get("detail") or "") + " " + label + "。").strip()
        notes.append(f"持股水位使用的指數資料日是 {tw_date}，不是 {quote_date}。")
    return position


def pick_reasons(stock: dict) -> list[str]:
    reasons = [f"漲 {stock['change_pct']:.2f}%，還沒到漲停附近", f"價位在今日區間偏高（{stock['pressure']:+.0f}）"]
    if stock["rvol"] is not None:
        reasons.append(f"成交量能是昨天同時段的 {stock['rvol']:.1f} 倍")
    if stock.get("inst_streak") and stock["inst_streak"] >= 2:
        reasons.append(f"三大法人連買 {stock['inst_streak']} 天")
    if stock["inst_value"]:
        side = "買超" if stock["inst_value"] > 0 else "賣超"
        reasons.append(f"三大法人{side} {abs(stock['inst_value']) / 1e8:.2f} 億")
    return reasons


def is_pick(stock: dict) -> bool:
    return (
        PICK_MIN_GAIN <= stock["change_pct"] < PICK_MAX_GAIN
        and stock["value"] >= PICK_MIN_VALUE
        and stock["pressure"] >= PICK_MIN_PRESSURE * 100
        and (stock["rvol"] is None or stock["rvol"] >= 1.0)
        and stock.get("inst_missing") is not True
        and (stock["inst_value"] is None or stock["inst_value"] >= 0)
    )


def classify(sector: dict, days: int = 1) -> str:
    deltas = sector.get("share_deltas") or []
    returns = sector.get("window_returns") or []
    delta = deltas[days - 1] if len(deltas) >= days else sector["share_delta"]
    change = returns[days - 1] if len(returns) >= days and returns[days - 1] is not None else sector["change_pct"]
    threshold = SHIFT_THRESHOLD * days
    if delta is not None:
        if delta >= threshold and change > 0:
            return "inflow"
        if delta <= -threshold and change < 0:
            return "outflow"
        return "neutral"
    if sector["change_pct"] > 1 and sector["pressure"] > 20:
        return "inflow"
    if sector["change_pct"] < -1 and sector["pressure"] < -20:
        return "outflow"
    return "neutral"


def window_metrics(stocks: list[dict], windows: list[dict]) -> tuple[list, list, list]:
    deltas, returns, path = [], [], []
    for window in windows:
        members = [s for s in stocks if window["values"].get(s["code"])]
        if not members or window["today"] <= 0 or window["prev"] <= 0:
            deltas.append(None)
            returns.append(None)
            path.append(None)
            continue
        share_now = sum(s["value"] for s in members) / window["today"] * 100
        share_prev = sum(window["values"][s["code"]] for s in members) / window["prev"] * 100
        deltas.append(round(share_now - share_prev, 2))
        day_value = sum(window["values"].get(s["code"], 0) for s in stocks)
        path.append(round(day_value / window["prev"] * 100, 2))
        weighted = []
        for stock in members:
            close = window["closes"].get(stock["code"])
            if close:
                weighted.append(((stock["price"] / close - 1) * 100, stock["value"]))
        weight = sum(item[1] for item in weighted)
        returns.append(round(sum(ret * value for ret, value in weighted) / weight, 2) if weight else None)
    return deltas, returns, path


def summarize_group(
    name: str,
    stocks: list[dict],
    total_value: float,
    comparable_today: float,
    comparable_prev: float,
    has_baseline: bool,
    progress: float,
    windows: list[dict] | None = None,
) -> dict | None:
    value = sum(s["value"] for s in stocks)
    if value <= 0:
        return None
    today_cmp = sum(s["value"] for s in stocks if s["prev_value"])
    prev_cmp = sum(s["prev_value"] for s in stocks if s["prev_value"])
    share_now = today_cmp / comparable_today * 100 if has_baseline else None
    share_prev = prev_cmp / comparable_prev * 100 if has_baseline else None
    inst_missing = any(s.get("inst_missing") for s in stocks)
    inst_values = [s["inst_value"] for s in stocks if s["inst_value"] is not None]
    stocks = sorted(stocks, key=lambda s: s["value"], reverse=True)
    top = stocks[0]
    leader = {
        "code": top["code"],
        "name": top["name"],
        "change_pct": top["change_pct"],
        "value": top["value"],
    }
    picks = [s for s in stocks if is_pick(s)]
    picks.sort(key=lambda s: ((s["rvol"] or 1.0) * s["value"]), reverse=True)
    for stock in picks:
        risks = []
        if stock["change_pct"] >= 7:
            risks.append("漲幅已高，接近候選上限 8.5%")
        if stock.get("inst_missing"):
            risks.append("這個市場的法人資料還沒到，不能當成零或賣超")
        elif stock.get("inst_value") is None:
            risks.append("法人資料收盤後才公布，隔日開盤可能已經變動")
        elif stock["inst_value"] < 0:
            risks.append("三大法人目前是賣超")
        stock["risks"] = risks
    deltas, returns, path = window_metrics(stocks, windows or [])
    sector = {
        "name": name,
        "count": len(stocks),
        "value": value,
        "share": round(value / total_value * 100, 2) if total_value else 0.0,
        "share_now": None if share_now is None else round(share_now, 2),
        "share_prev": None if share_prev is None else round(share_prev, 2),
        "share_delta": None if share_now is None else round(share_now - share_prev, 2),
        "share_deltas": deltas,
        "window_returns": returns,
        "share_path": path,
        "change_pct": round(sum(s["value"] * s["change_pct"] for s in stocks) / value, 2),
        "pressure": round(sum(s["value"] * s["pressure"] for s in stocks) / value),
        "rvol": round(today_cmp / (prev_cmp * progress), 2) if prev_cmp else None,
        "up": sum(1 for s in stocks if s["change_pct"] > 0),
        "down": sum(1 for s in stocks if s["change_pct"] < 0),
        "inst_value": None if inst_missing or not inst_values else sum(inst_values),
        "leader": leader,
        "picks": [dict(s, reasons=pick_reasons(s)) for s in picks[:6]],
        "stocks": stocks[:STOCKS_PER_SECTOR],
    }
    sector["signal"] = classify(sector)
    for stock in sector["stocks"] + sector["picks"]:
        stock.pop("prev_value", None)
    return sector


def _stocks_from_quotes(
    quotes: dict[str, dict],
    companies: dict[str, dict],
    baseline: dict,
    institutions: dict[str, dict],
    streaks: dict,
    inst_status: dict,
    progress: float,
    live: bool,
) -> tuple[dict[str, dict], dict[str, list[dict]]]:
    stocks_by_code: dict[str, dict] = {}
    groups: dict[str, list[dict]] = {}
    for code, quote in quotes.items():
        info = companies.get(code)
        if not info or info["industry"] in EXCLUDED_INDUSTRIES or quote["value"] <= 0:
            continue
        prev_value = baseline.get(code)
        flow = institutions.get(code)
        st = streaks.get(code) or {}
        stock = {
            "code": code,
            "name": info["name"],
            "market": info["market"],
            "price": round(quote["price"], 2),
            "change_pct": round((quote["price"] / quote["prev"] - 1) * 100, 2),
            "value": round(quote["value"]),
            "prev_value": prev_value,
            "pressure": round(close_location(quote["high"], quote["low"], quote["price"]) * 100),
            "rvol": round(quote["value"] / (prev_value * progress), 2) if prev_value else None,
            "inst_value": round(flow["inst_shares"] * quote["price"]) if flow else None,
            "inst_missing": (not live) and (
                (info.get("ex") == "tse" and not inst_status.get("listed_ok"))
                or (info.get("ex") == "otc" and not inst_status.get("otc_ok"))
            ),
            "inst_streak": st.get("inst_streak", 0),
        }
        stocks_by_code[code] = stock
        groups.setdefault(info["industry"], []).append(stock)
    return stocks_by_code, groups


def build_groups(groups: dict[str, list[dict]], total_value: float, comparable_today: float, comparable_prev: float, has_baseline: bool, progress: float, windows: list[dict] | None = None) -> list[dict]:
    sectors = []
    for name, stocks in groups.items():
        sector = summarize_group(name, stocks, total_value, comparable_today, comparable_prev, has_baseline, progress, windows)
        if sector:
            sectors.append(sector)
    if has_baseline:
        sectors.sort(key=lambda s: s["share_delta"], reverse=True)
    else:
        sectors.sort(key=lambda s: s["change_pct"] * s["share"], reverse=True)
    return sectors


def _path_label(open_pct: float, from_open_pct: float) -> str:
    if open_pct >= 0.15:
        head = "開高"
    elif open_pct <= -0.15:
        head = "開低"
    else:
        head = "平開"
    if from_open_pct >= 0.15:
        tail = "走高"
    elif from_open_pct <= -0.15:
        tail = "走低"
    else:
        tail = "在開盤附近"
    return head + tail


def build_session_view(quotes: dict[str, dict], notes: list[str]) -> dict:
    view = {"night": None, "range": None, "index": None, "gap_up": 0, "gap_up_below_open": 0, "gap_up_above_open": 0}
    try:
        index = CACHE.get("tw:index", 45, load_index_quote)
    except NETWORK_ERRORS as exc:
        notes.append(f"加權指數暫時讀不到（{exc}）")
        index = None
    if index and index.get("open"):
        open_pct = (index["open"] / index["prev"] - 1) * 100
        from_open = (index["price"] / index["open"] - 1) * 100
        view["index"] = {
            "date": index["date"],
            "time": index["time"],
            "prev": round(index["prev"], 2),
            "open": round(index["open"], 2),
            "price": round(index["price"], 2),
            "open_pct": round(open_pct, 2),
            "from_open_pct": round(from_open, 2),
            "label": _path_label(open_pct, from_open),
        }
    try:
        night = CACHE.get("tw:night-tx", 600, latest_night_tx)
    except NETWORK_ERRORS as exc:
        notes.append(f"台指期夜盤暫時讀不到（{exc}）")
        night = None
    if night:
        estimate = None
        if index:
            estimate = round(index["prev"] * (1 + night["change_pct"] / 100), 2)
        view["night"] = {**night, "estimate_open": estimate}
    try:
        view["range"] = CACHE.get("tw:index-range", 6 * 3600, load_index_range)
    except NETWORK_ERRORS as exc:
        notes.append(f"當日區間暫時算不出來（{exc}）")
    for quote in quotes.values():
        open_price = quote.get("open")
        prev = quote.get("prev")
        price = quote.get("price")
        if not open_price or not prev or open_price < prev * 1.0015:
            continue
        view["gap_up"] += 1
        if price < open_price:
            view["gap_up_below_open"] += 1
        elif price > open_price:
            view["gap_up_above_open"] += 1
    return view


def _futures_or_note(notes: list[str]) -> dict | None:
    try:
        return CACHE.get("tw:futures", 1800, load_futures)
    except NETWORK_ERRORS as exc:
        notes.append(f"期貨法人資料暫時讀不到（{exc}）")
        return None


def _call_with_timeout(fn, seconds: float, fallback):
    pool = ThreadPoolExecutor(max_workers=1)
    try:
        return pool.submit(fn).result(timeout=seconds)
    except Exception:
        return fallback
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


def _after_close_now() -> bool:
    now = datetime.now(TW_TZ)
    minutes = now.hour * 60 + now.minute
    return now.weekday() >= 5 or minutes >= 13 * 60 + 30


def _publish_progress(stage: str, **extra) -> None:
    with _BOARD_LOCK:
        _BOARD["stage"] = stage
        _BOARD["progress"].update(extra)
        _BOARD["updated_at"] = datetime.now(TW_TZ).strftime("%Y-%m-%d %H:%M:%S")


def build_tw_sectors() -> dict:
    companies, notes = get_companies()
    notes = list(notes)
    _publish_progress("companies", companies=len(companies))
    today = datetime.now(TW_TZ).date()
    quotes = {}
    quote_date = ""
    quote_time = ""
    quote_notes = []
    coverage = {}
    if _after_close_now():
        _publish_progress("official_close")
        try:
            def _listed_ready(listed_quotes, listed_date, listed_notes):
                with _BOARD_LOCK:
                    current = _BOARD.get("payload")
                    if current and current.get("quote_date") and current.get("status") == "ready":
                        return
                cov = coverage_report(companies, listed_quotes, 0, 0)
                cov["source"] = "official_close"
                cov["listed_date"] = listed_date
                cov["otc_date"] = ""
                with _BOARD_LOCK:
                    _BOARD["payload"] = {
                        "market": "tw",
                        "status": "loading",
                        "generated_at": datetime.now(TW_TZ).strftime("%Y-%m-%d %H:%M:%S"),
                        "quote_date": listed_date,
                        "quote_time": "收盤",
                        "live": False,
                        "rankings_valid": False,
                        "rankings_provisional": False,
                        "coverage": cov,
                        "notes": notes + listed_notes + ["目前先顯示上市官方收盤，上櫃還在讀取。"],
                        "sectors": [],
                        "themes": [],
                        "history_days": 0,
                        "history_dates": [],
                        "total_value": None,
                        "up": None,
                        "down": None,
                        "progress": {
                            "listed_received": cov.get("listed_received") or 0,
                            "listed_expected": cov.get("listed_requested") or 0,
                            "otc_received": 0,
                            "otc_expected": cov.get("otc_requested") or 0,
                        },
                    }
            def _otc_ready(otc_quotes, otc_date, otc_notes):
                with _BOARD_LOCK:
                    current = _BOARD.get("payload")
                    if current and current.get("status") == "ready" and current.get("sectors"):
                        return
                cov = coverage_report(companies, otc_quotes, 0, 0)
                cov["source"] = "official_close+mis_otc"
                cov["otc_source"] = "mis_fallback"
                with _BOARD_LOCK:
                    _BOARD["payload"] = {
                        "market": "tw",
                        "status": "loading",
                        "generated_at": datetime.now(TW_TZ).strftime("%Y-%m-%d %H:%M:%S"),
                        "quote_date": otc_date,
                        "quote_time": "收盤",
                        "live": False,
                        "rankings_valid": bool(cov.get("trustworthy")),
                        "coverage": cov,
                        "notes": notes + otc_notes + ["上市收盤與上櫃 MIS 行情已到，族群排行還在計算。"],
                        "sectors": [],
                        "themes": [],
                        "total_value": None,
                        "up": None,
                        "down": None,
                    }
            quotes, quote_date, quote_time, quote_notes, coverage = load_official_close(
                today, companies, on_listed=_listed_ready, on_otc=_otc_ready, on_official=_official_otc_arrived
            )
        except RuntimeError as exc:
            notes.append(f"收盤後官方全市場資料還沒齊（{exc}）。")
    if not quotes:
        try:
            quotes, quote_date, quote_time, quote_notes, coverage = CACHE.get(
                "tw:live-quotes",
                LIVE_TTL,
                lambda: load_live_quotes(companies),
            )
            if _after_close_now():
                notes.append("今日官方收盤尚未完整公布，目前顯示盤中最後行情，不是官方收盤統計。")
        except RuntimeError:
            quotes, quote_date, quote_time, quote_notes, coverage = load_close_quotes(companies)
            notes.append("即時與今日官方收盤都讀不到，目前顯示前一交易日收盤。")
    notes += quote_notes
    progress, live = session_state(quote_date, quote_time)
    today_iso = datetime.now(TW_TZ).date().isoformat()
    if (not live) and quote_time == "收盤" and quote_date and quote_date == today_iso:
        quotes = _tag_quote_sources(quotes, coverage, companies)
        source_bits = {
            key: coverage.get(key)
            for key in ("source", "listed_date", "otc_date", "otc_source", "date_mismatch", "retried")
        }
        quotes, filled = merge_same_day_close_quotes(quote_date, quotes)
        coverage = coverage_report(
            companies,
            quotes,
            coverage.get("failed_batches") or 0,
            coverage.get("batch_count") or 0,
        )
        for key, value in source_bits.items():
            if value not in (None, ""):
                coverage[key] = value
        if source_bits.get("date_mismatch"):
            coverage["trustworthy"] = False
            coverage["date_mismatch"] = True
        coverage["filled_from_earlier"] = filled
        if filled:
            notes.append(f"有 {filled} 檔沿用同日稍早的收盤行情。")
    with _BOARD_LOCK:
        current_ready = _BOARD.get("payload")
        keep_ready = bool(current_ready and current_ready.get("status") == "ready" and current_ready.get("quote_date"))
    if not keep_ready:
      with _BOARD_LOCK:
        _BOARD["payload"] = {
            "market": "tw",
            "status": "loading",
            "generated_at": datetime.now(TW_TZ).strftime("%Y-%m-%d %H:%M:%S"),
            "quote_date": quote_date,
            "quote_time": quote_time,
            "live": False,
            "rankings_valid": False,
            "rankings_provisional": False,
            "coverage": coverage,
            "notes": notes + ["行情已讀到，族群比較還在計算。"],
            "sectors": [],
            "themes": [],
            "history_days": 0,
            "history_dates": [],
            "total_value": None,
            "up": None,
            "down": None,
            "progress": {
                "listed_received": coverage.get("listed_received") or 0,
                "listed_expected": coverage.get("listed_requested") or 0,
                "otc_received": coverage.get("otc_received") or 0,
                "otc_expected": coverage.get("otc_requested") or 0,
            },
        }
    listed_got = coverage.get("listed_received") or 0
    otc_got = coverage.get("otc_received") or 0
    _publish_progress(
        "quotes",
        listed_received=listed_got,
        listed_expected=coverage.get("listed_requested") or 0,
        otc_received=otc_got,
        otc_expected=coverage.get("otc_requested") or 0,
        received=coverage.get("received") or 0,
        expected=coverage.get("requested") or 0,
    )
    rankings_valid = bool(coverage.get("trustworthy"))
    rankings_provisional = bool(coverage.get("provisional"))
    baseline, base_date, base_notes = CACHE.get(f"tw:baseline:{quote_date}", 3600, lambda: load_baseline(quote_date))
    notes += base_notes
    progress, live = session_state(quote_date, quote_time)

    institutions: dict[str, dict] = {}
    inst_snapshot = {"flows": {}, "listed_ok": False, "otc_ok": False, "complete": False, "listed_date": "", "otc_date": "", "listed_count": 0, "otc_count": 0, "version": 0, "listed": {}, "otc": {}}
    streak_ref = base_date or quote_date
    with ThreadPoolExecutor(max_workers=3) as pool:
        inst_f = None if live else pool.submit(lambda: load_institutions(quote_date))
        streak_f = pool.submit(lambda: CACHE.get(f"tw:streaks:{streak_ref}", 6 * 3600, lambda: load_inst_streaks(streak_ref)))
        hist_f = pool.submit(lambda: CACHE.get(f"tw:history:{quote_date}", 6 * 3600, lambda: load_history(quote_date, 10)))
        theme_f = pool.submit(lambda: CACHE.get("tw:themes", 6 * 3600, load_themes))
        if inst_f:
            try:
                inst_f.result()
            except NETWORK_ERRORS as exc:
                notes.append(f"法人資料暫時讀不到（{exc}）")
        try:
            streaks = streak_f.result()
        except NETWORK_ERRORS:
            streaks = {}
        try:
            history = hist_f.result()
        except NETWORK_ERRORS as exc:
            history = []
            notes.append(f"近 10 日成交讀不到（{exc}）")
        try:
            theme_book = theme_f.result()
        except NETWORK_ERRORS as exc:
            theme_book = {}
            notes.append(f"主題分類暫時讀不到，先看官方產業（{exc}）")
    if not live:
        inst_snapshot = institution_snapshot(quote_date)
        institutions = dict(inst_snapshot.get("flows") or {})
        inst_status = inst_snapshot
        if not inst_status.get("complete"):
            retry_missing_institutions(quote_date)
        notes += institution_notes(inst_snapshot)
    else:
        inst_status = {"listed_ok": False, "otc_ok": False, "complete": False, "listed_date": "", "otc_date": "", "listed_count": 0, "otc_count": 0, "version": 0}
    if institutions:
        streak_ref = quote_date

    stocks_by_code, groups = _stocks_from_quotes(
        quotes, companies, baseline, institutions, streaks, inst_status, progress, live
    )
    matched_listed, matched_otc = _institution_match_counts(stocks_by_code, companies, inst_snapshot if not live else {})

    total_value = sum(stock["value"] for stock in stocks_by_code.values())
    comparable_today = sum(s["value"] for s in stocks_by_code.values() if s["prev_value"])
    comparable_prev = sum(s["prev_value"] for s in stocks_by_code.values() if s["prev_value"])
    has_baseline = comparable_today > 0 and comparable_prev > 0

    windows = []
    for session in history:
        values = session.get("values") or {}
        closes = session.get("closes") or {}
        today_cmp = sum(stock["value"] for code, stock in stocks_by_code.items() if values.get(code))
        prev_cmp = sum(values[code] for code in stocks_by_code if values.get(code))
        windows.append({
            "date": session["date"],
            "values": values,
            "closes": closes,
            "today": today_cmp,
            "prev": prev_cmp,
        })
    if windows and not has_baseline:
        base_date = windows[0]["date"]
    if windows:
        notes.append("近況歷史含倉庫內已保存的公開收盤資料，種子最新日期 2026-12-28。")
    if len(windows) < 10:
        notes.append(f"近況只取得 {len(windows)} 個交易日，拉桿最長看到第 {len(windows) or 1} 日。")
    elif live:
        notes.append("拉桿 1 到 10 日：今天的成交比重，減去那麼多個交易日前那一天的比重。盤中的今天還沒收完，天數愈短愈容易晃。")
    else:
        notes.append("拉桿 1 到 10 日：今天的成交比重，減去那麼多個交易日前那一天的比重。")

    theme_groups: dict[str, list[dict]] = {}
    theme_as_of = ""
    try:
        theme_as_of = theme_book.get("as_of") or ""
        for theme in theme_book.get("themes") or []:
            members = []
            for code, role in (theme.get("members") or {}).items():
                stock = stocks_by_code.get(code)
                if not stock:
                    continue
                members.append(dict(stock, role=role) if role else dict(stock))
            if len(members) >= 2:
                theme_groups[theme["name"]] = members
        if theme_groups:
            notes.append(
                f"主題成員來自 shioaji-data（公開文件整理，資料日 {theme_as_of or '未標示'}）。"
                "一檔股票可以同時屬於多個主題，主題比重加總會超過 100%。"
            )
    except NETWORK_ERRORS as exc:
        notes.append(f"主題分類暫時讀不到，先看官方產業（{exc}）")
    themes = build_groups(theme_groups, total_value, comparable_today, comparable_prev, has_baseline, progress, windows)
    sectors = build_groups(groups, total_value, comparable_today, comparable_prev, has_baseline, progress, windows)
    all_stocks = list(stocks_by_code.values())
    up_count = sum(1 for s in all_stocks if s["change_pct"] > 0)
    down_count = sum(1 for s in all_stocks if s["change_pct"] < 0)
    avg_pressure = (sum(s["value"] * s["pressure"] for s in all_stocks) / total_value) if total_value else 0.0
    inflow_n = sum(1 for s in sectors if s["signal"] == "inflow")
    outflow_n = sum(1 for s in sectors if s["signal"] == "outflow")
    temperature = market_temperature(up_count, down_count, avg_pressure, inflow_n, outflow_n)
    preliminary = complete_board({
        "market": "tw",
        "status": "preliminary",
        "generated_at": datetime.now(TW_TZ).strftime("%Y-%m-%d %H:%M:%S"),
        "quote_date": quote_date,
        "quote_time": quote_time,
        "live": live,
        "base_date": base_date,
        "has_baseline": has_baseline,
        "has_institutions": bool(inst_status.get("complete")) if not live else False,
        "institutions_listed": bool(inst_status.get("listed_ok")),
        "institutions_otc": bool(inst_status.get("otc_ok")),
        "institutions_listed_date": inst_status.get("listed_date") or None,
        "institutions_otc_date": inst_status.get("otc_date") or None,
        "institution_version": inst_status.get("version") or 0,
        "institutions_read_at": inst_status.get("read_at") or None,
        "institutions_listed_count": inst_status.get("listed_count") or 0,
        "institutions_otc_count": inst_status.get("otc_count") or 0,
        "institution_matched_listed": matched_listed,
        "institution_matched_otc": matched_otc,
        "rankings_valid": rankings_valid,
        "rankings_provisional": rankings_provisional,
        "coverage": coverage,
        "data_source": coverage.get("source") or ("official_close" if quote_time == "收盤" else "mis"),
        "total_value": total_value,
        "up": up_count,
        "down": down_count,
        "temperature": temperature,
        "notes": notes + ["族群排行已可看，大盤與期貨資料還在補。"],
        "sectors": sectors,
        "themes": themes,
        "history_days": len(windows),
        "history_dates": [window["date"] for window in windows],
        "futures": None,
        "session_view": None,
        "position": None,
    })
    with _BOARD_LOCK:
        current = _BOARD.get("payload")
        if current and current.get("status") == "ready" and current.get("sectors"):
            pass
        elif not (current and current.get("sectors") and _coverage_received(current) > (coverage.get("received") or 0)):
            _BOARD["payload"] = preliminary
            _BOARD["status"] = "preliminary"
    generated_at = datetime.now(TW_TZ).strftime("%Y-%m-%d %H:%M:%S")
    futures = _call_with_timeout(lambda: _futures_or_note(notes), 8, None)
    session_view = _call_with_timeout(lambda: build_session_view(quotes, notes), 8, None)
    position = _call_with_timeout(lambda: _position_or_note(notes, _live_index(), quote_date), 8, None)
    if _section_ready(position):
        _remember_position(quote_date, position, generated_at)
    else:
        previous_position = _kept_position(quote_date)
        if previous_position and _section_ready(previous_position):
            position = _keep_position(previous_position, previous_position.get("as_of") or generated_at)
            notes.append(f"持股水位沿用 {position.get('as_of')} 的結果，這次指數沒讀到。")
        elif position is None:
            position = pending_position()
            notes.append("持股水位讀取中。")
        else:
            position = failed_position("持股水位暫時讀不到。")
    if not _section_ready(futures):
        with _BOARD_LOCK:
            previous_board = _BOARD.get("payload") or {}
        if previous_board.get("quote_date") == quote_date and _section_ready(previous_board.get("futures")):
            futures = previous_board.get("futures")
        elif futures is None:
            futures = pending_futures()
        else:
            futures = failed_futures("期貨法人資料暫時讀不到。")
    if not _section_ready(session_view):
        with _BOARD_LOCK:
            previous_board = _BOARD.get("payload") or {}
        if previous_board.get("quote_date") == quote_date and _section_ready(previous_board.get("session_view")):
            session_view = previous_board.get("session_view")
        elif session_view is None:
            session_view = pending_session()
        else:
            session_view = failed_session("開盤前後資料暫時讀不到。")
    _LAST_BUILD.clear()
    _LAST_BUILD.update({
        "quote_date": quote_date,
        "quote_time": quote_time,
        "quotes": {code: dict(quote) for code, quote in quotes.items()},
        "companies": companies,
        "baseline": baseline,
        "base_date": base_date,
        "history": history,
        "theme_book": theme_book,
        "streaks": streaks,
        "progress": progress,
        "live": live,
        "coverage": dict(coverage),
        "notes": [note for note in notes if not _institution_note(note)],
        "rankings_valid": rankings_valid,
        "rankings_provisional": rankings_provisional,
        "has_baseline": has_baseline,
    })
    return complete_board({
        "market": "tw",
        "generated_at": generated_at,
        "quote_date": quote_date,
        "quote_time": quote_time,
        "live": live,
        "progress": round(progress, 3),
        "base_date": base_date,
        "has_baseline": has_baseline,
        "has_institutions": bool(inst_status.get("complete")) if not live else False,
        "institutions_listed": bool(inst_status.get("listed_ok")),
        "institutions_otc": bool(inst_status.get("otc_ok")),
        "institutions_listed_date": inst_status.get("listed_date") or None,
        "institutions_otc_date": inst_status.get("otc_date") or None,
        "institution_version": inst_status.get("version") or 0,
        "institutions_read_at": inst_status.get("read_at") or None,
        "institutions_listed_count": inst_status.get("listed_count") or 0,
        "institutions_otc_count": inst_status.get("otc_count") or 0,
        "institution_matched_listed": matched_listed,
        "institution_matched_otc": matched_otc,
        "total_value": total_value,
        "up": up_count,
        "down": down_count,
        "coverage": coverage,
        "rankings_valid": rankings_valid,
        "rankings_provisional": rankings_provisional,
        "missing_large": missing_large_names(quotes, baseline, companies),
        "status": "ready",
        "data_source": coverage.get("source") or ("official_close" if quote_time == "收盤" else "mis"),
        "temperature": temperature,
        "futures": futures,
        "session_view": session_view,
        "position": position,
        "notes": unique_notes(notes),
        "sectors": sectors,
        "themes": themes,
        "theme_as_of": theme_as_of,
        "history_days": len(windows),
        "history_dates": [window["date"] for window in windows],
        "sections_pending": any(
            (item or {}).get("status") == "loading"
            for item in (position, futures, session_view)
        ),
    })


def _windows_from_history(history: list[dict], stocks_by_code: dict[str, dict]) -> list[dict]:
    windows = []
    for session in history:
        values = session.get("values") or {}
        closes = session.get("closes") or {}
        today_cmp = sum(stock["value"] for code, stock in stocks_by_code.items() if values.get(code))
        prev_cmp = sum(values[code] for code in stocks_by_code if values.get(code))
        windows.append({
            "date": session["date"],
            "values": values,
            "closes": closes,
            "today": today_cmp,
            "prev": prev_cmp,
        })
    return windows


def _theme_groups(theme_book: dict, stocks_by_code: dict[str, dict]) -> tuple[dict[str, list[dict]], str]:
    theme_groups: dict[str, list[dict]] = {}
    theme_as_of = ""
    try:
        theme_as_of = theme_book.get("as_of") or ""
        for theme in theme_book.get("themes") or []:
            members = []
            for code, role in (theme.get("members") or {}).items():
                stock = stocks_by_code.get(code)
                if not stock:
                    continue
                members.append(dict(stock, role=role) if role else dict(stock))
            if len(members) >= 2:
                theme_groups[theme["name"]] = members
    except NETWORK_ERRORS:
        theme_groups = {}
    return theme_groups, theme_as_of


def _institution_match_counts(stocks_by_code: dict[str, dict], companies: dict[str, dict], snapshot: dict) -> tuple[int, int]:
    listed_flows = snapshot.get("listed") or {}
    otc_flows = snapshot.get("otc") or {}
    matched_listed = 0
    matched_otc = 0
    for code in stocks_by_code:
        exchange = (companies.get(code) or {}).get("ex")
        if exchange == "tse" and code in listed_flows:
            matched_listed += 1
        elif exchange == "otc" and code in otc_flows:
            matched_otc += 1
    return matched_listed, matched_otc


def _snapshot_recorded(payload: dict, snapshot: dict) -> bool:
    return (
        int(payload.get("institution_version") or 0) == int(snapshot.get("version") or 0)
        and int(payload.get("institutions_listed_count") or 0) == int(snapshot.get("listed_count") or 0)
        and int(payload.get("institutions_otc_count") or 0) == int(snapshot.get("otc_count") or 0)
        and bool(payload.get("has_institutions")) == bool(snapshot.get("complete"))
        and bool(payload.get("institutions_listed")) == bool(snapshot.get("listed_ok"))
        and bool(payload.get("institutions_otc")) == bool(snapshot.get("otc_ok"))
    )


def _institution_invariant_ok(payload: dict, snapshot: dict) -> bool:
    if not payload or payload.get("live"):
        return True
    if payload.get("institutions_listed") and snapshot.get("listed_ok"):
        if int(payload.get("institution_matched_listed") or 0) <= 0:
            return False
    if payload.get("institutions_otc") and snapshot.get("otc_ok"):
        if int(payload.get("institution_matched_otc") or 0) <= 0:
            return False
    if payload.get("institutions_listed") and not snapshot.get("listed_ok"):
        return False
    if payload.get("institutions_otc") and not snapshot.get("otc_ok"):
        return False
    if payload.get("has_institutions") and not snapshot.get("complete"):
        return False
    return True


def apply_same_day_institutions(payload: dict | None) -> dict | None:
    """Rebuild institution fields from the full same-day stock set."""
    if not payload or payload.get("live") or not payload.get("quote_date") or not payload.get("sectors"):
        return payload
    day = payload.get("quote_date") or ""
    if _LAST_BUILD.get("quote_date") != day:
        return payload
    status = institution_snapshot(day)
    if _snapshot_recorded(payload, status) and _institution_invariant_ok(payload, status):
        return payload
    quotes = kept_close_quotes(day) or dict(_LAST_BUILD.get("quotes") or {})
    if len(_LAST_BUILD.get("quotes") or {}) > len(quotes):
        quotes = dict(_LAST_BUILD.get("quotes") or {})
    companies = _LAST_BUILD.get("companies") or {}
    baseline = _LAST_BUILD.get("baseline") or {}
    streaks = _LAST_BUILD.get("streaks") or {}
    history = _LAST_BUILD.get("history") or []
    theme_book = _LAST_BUILD.get("theme_book") or {}
    progress = float(_LAST_BUILD.get("progress") or 1.0)
    live = bool(_LAST_BUILD.get("live"))
    institutions = dict(status.get("flows") or {})
    stocks_by_code, groups = _stocks_from_quotes(
        quotes, companies, baseline, institutions, streaks, status, progress, live
    )
    matched_listed, matched_otc = _institution_match_counts(stocks_by_code, companies, status)
    if not stocks_by_code:
        return payload
    total_value = sum(stock["value"] for stock in stocks_by_code.values())
    comparable_today = sum(s["value"] for s in stocks_by_code.values() if s["prev_value"])
    comparable_prev = sum(s["prev_value"] for s in stocks_by_code.values() if s["prev_value"])
    has_baseline = comparable_today > 0 and comparable_prev > 0
    windows = _windows_from_history(history, stocks_by_code)
    theme_groups, theme_as_of = _theme_groups(theme_book, stocks_by_code)
    themes = build_groups(theme_groups, total_value, comparable_today, comparable_prev, has_baseline, progress, windows)
    sectors = build_groups(groups, total_value, comparable_today, comparable_prev, has_baseline, progress, windows)
    all_stocks = list(stocks_by_code.values())
    up_count = sum(1 for s in all_stocks if s["change_pct"] > 0)
    down_count = sum(1 for s in all_stocks if s["change_pct"] < 0)
    avg_pressure = (sum(s["value"] * s["pressure"] for s in all_stocks) / total_value) if total_value else 0.0
    inflow_n = sum(1 for s in sectors if s["signal"] == "inflow")
    outflow_n = sum(1 for s in sectors if s["signal"] == "outflow")
    notes = [
        note
        for note in (payload.get("notes") or [])
        if not _institution_note(note) and not str(note).startswith(KEPT_BOARD_NOTE_PREFIX)
    ]
    if not live:
        notes.extend(institution_notes(status))
    rebuilt = dict(payload)
    rebuilt.update({
        "generated_at": datetime.now(TW_TZ).strftime("%Y-%m-%d %H:%M:%S"),
        "has_institutions": bool(status.get("complete")) if not live else False,
        "institutions_listed": bool(status.get("listed_ok")),
        "institutions_otc": bool(status.get("otc_ok")),
        "institutions_listed_date": status.get("listed_date") or None,
        "institutions_otc_date": status.get("otc_date") or None,
        "institution_version": status.get("version") or 0,
        "institutions_read_at": status.get("read_at") or None,
        "institutions_listed_count": status.get("listed_count") or 0,
        "institutions_otc_count": status.get("otc_count") or 0,
        "institution_matched_listed": matched_listed,
        "institution_matched_otc": matched_otc,
        "has_baseline": has_baseline,
        "total_value": total_value,
        "up": up_count,
        "down": down_count,
        "temperature": market_temperature(up_count, down_count, avg_pressure, inflow_n, outflow_n),
        "notes": unique_notes(notes),
        "sectors": sectors,
        "themes": themes,
        "theme_as_of": theme_as_of or payload.get("theme_as_of"),
        "history_days": len(windows),
        "history_dates": [window["date"] for window in windows],
        "missing_large": missing_large_names(quotes, baseline, companies),
    })
    coverage = dict(rebuilt.get("coverage") or {})
    if quotes and companies:
        fresh = coverage_report(companies, quotes, coverage.get("failed_batches") or 0, coverage.get("batch_count") or 0)
        for key in ("source", "listed_date", "otc_date", "otc_source", "date_mismatch", "filled_from_earlier", "retried"):
            if coverage.get(key) not in (None, ""):
                fresh[key] = coverage.get(key)
        rebuilt["coverage"] = fresh
        rebuilt["rankings_valid"] = bool(fresh.get("trustworthy"))
        rebuilt["rankings_provisional"] = bool(fresh.get("provisional"))
    if rebuilt.get("position") is None:
        kept_position = _kept_position(day)
        if kept_position:
            rebuilt["position"] = _keep_position(kept_position, kept_position.get("as_of") or rebuilt.get("generated_at") or "")
    return complete_board(rebuilt)


def _keep_same_day_sections(current: dict | None, chosen: dict | None) -> dict | None:
    if not chosen:
        return chosen
    kept = dict(chosen)
    if current and current.get("quote_date") and current.get("quote_date") == kept.get("quote_date"):
        if not _section_ready(kept.get("position")) and _section_ready(current.get("position")):
            kept["position"] = _keep_position(current["position"], current["position"].get("as_of") or current.get("generated_at") or "")
            notes = list(kept.get("notes") or [])
            notes.append(f"持股水位沿用 {kept['position'].get('as_of')} 的結果，這次指數沒讀到。")
            kept["notes"] = notes
        if not _section_ready(kept.get("futures")) and _section_ready(current.get("futures")):
            kept["futures"] = current.get("futures")
        if not _section_ready(kept.get("session_view")) and _section_ready(current.get("session_view")):
            kept["session_view"] = current.get("session_view")
    kept["notes"] = unique_notes(kept.get("notes") or [])
    return kept


def _hide_institution_sums(payload: dict, snapshot: dict) -> dict:
    hidden = dict(payload)
    if not snapshot.get("listed_ok"):
        hidden["institutions_listed"] = False
    if not snapshot.get("otc_ok"):
        hidden["institutions_otc"] = False
    if not hidden.get("institutions_listed") or int(hidden.get("institution_matched_listed") or 0) <= 0:
        hidden["institutions_listed"] = False
    if not hidden.get("institutions_otc") or int(hidden.get("institution_matched_otc") or 0) <= 0:
        hidden["institutions_otc"] = False
    hidden["has_institutions"] = bool(hidden.get("institutions_listed") and hidden.get("institutions_otc"))
    if not hidden["has_institutions"]:
        for group in (hidden.get("sectors") or []) + (hidden.get("themes") or []):
            group["inst_value"] = None
        notes = [note for note in (hidden.get("notes") or []) if not _institution_note(note)]
        notes.extend(institution_notes({
            "complete": False,
            "listed_ok": bool(hidden.get("institutions_listed")),
            "otc_ok": bool(hidden.get("institutions_otc")),
        }))
        hidden["notes"] = unique_notes(notes)
    return hidden


def finalize_institutions(payload: dict | None) -> dict | None:
    if not payload or payload.get("live") or not payload.get("quote_date") or not payload.get("sectors"):
        return payload
    snapshot = institution_snapshot(payload.get("quote_date") or "")
    if _snapshot_recorded(payload, snapshot) and _institution_invariant_ok(payload, snapshot):
        if snapshot.get("complete"):
            cleaned = dict(payload)
            cleaned["notes"] = unique_notes([note for note in (payload.get("notes") or []) if not _institution_note(note)])
            return cleaned
        return payload
    rebuilt = apply_same_day_institutions(payload) or payload
    snapshot = institution_snapshot(payload.get("quote_date") or "")
    if _snapshot_recorded(rebuilt, snapshot) and _institution_invariant_ok(rebuilt, snapshot):
        return rebuilt
    return _hide_institution_sums(rebuilt, snapshot)


def _publish_board(payload: dict) -> dict:
    payload = finalize_institutions(payload) or payload
    chosen = complete_board(payload)
    CACHE._items["tw:sectors"] = (__import__("time").time(), chosen)
    _write_sector_snapshot(chosen)
    with _BOARD_LOCK:
        _BOARD["payload"] = chosen
        _BOARD["status"] = "ready"
        _BOARD["error"] = ""
        _BOARD["updated_at"] = chosen.get("generated_at")
    return chosen


def _on_institutions_ready(day_iso: str) -> None:
    with _BOARD_LOCK:
        current = _BOARD.get("payload")
    if not current or current.get("quote_date") != day_iso or current.get("live"):
        return
    rebuilt = apply_same_day_institutions(current)
    if not rebuilt:
        return
    rebuilt = _keep_same_day_sections(current, rebuilt)
    _publish_board(rebuilt)


def _read_sector_snapshot() -> dict | None:
    if not SECTOR_LAST.exists():
        return None
    try:
        payload = json.loads(SECTOR_LAST.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if payload.get("generated_at") and payload.get("coverage"):
        return payload
    return None


def _coverage_received(payload: dict | None) -> int:
    if not payload:
        return 0
    return int((payload.get("coverage") or {}).get("received") or 0)


BOARD_KEYS = (
    "market", "status", "generated_at", "quote_date", "quote_time", "live", "base_date",
    "has_baseline", "has_institutions", "rankings_valid", "rankings_provisional", "coverage",
    "data_source", "total_value", "up", "down", "temperature", "futures", "session_view",
    "position", "notes", "sectors", "themes", "history_days", "history_dates", "theme_as_of",
    "missing_large", "error",
)


def complete_board(payload: dict) -> dict:
    filled = dict(payload)
    for key in BOARD_KEYS:
        filled.setdefault(key, None)
    if filled.get("notes") is None:
        filled["notes"] = []
    if filled.get("sectors") is None:
        filled["sectors"] = []
    if filled.get("themes") is None:
        filled["themes"] = []
    if filled.get("history_dates") is None:
        filled["history_dates"] = []
    if filled.get("coverage") is None:
        filled["coverage"] = {}
    return filled


def _board_richness(payload: dict | None) -> int:
    if not payload:
        return 0
    score = 0
    if payload.get("sectors"):
        score += 1
    if payload.get("up") is not None and payload.get("down") is not None:
        score += 2
    if payload.get("temperature"):
        score += 2
    if payload.get("has_baseline") is not None:
        score += 1
    if payload.get("status") == "ready":
        score += 2
    if payload.get("futures") or payload.get("position"):
        score += 1
    return score


def choose_snapshot(current: dict | None, incoming: dict | None) -> dict | None:
    """Keep the more complete same-session board. Newer sessions may replace it."""
    if not incoming:
        return current
    if not current or not current.get("quote_date"):
        return incoming
    if not incoming.get("quote_date"):
        return current
    if incoming["quote_date"] > current["quote_date"]:
        return incoming
    if incoming["quote_date"] < current["quote_date"]:
        return current
    current_close = current.get("quote_time") == "收盤" and str(current.get("data_source") or "").startswith("official")
    incoming_close = incoming.get("quote_time") == "收盤" and str(incoming.get("data_source") or "").startswith("official")
    if current_close and not incoming_close:
        return current
    incoming_official = (incoming.get("coverage") or {}).get("otc_source") == "official_close"
    current_fallback = (current.get("coverage") or {}).get("otc_source") == "mis_fallback"
    if (
        incoming_official
        and current_fallback
        and incoming.get("rankings_valid")
        and _coverage_received(incoming) >= _coverage_received(current)
    ):
        return incoming
    if current.get("status") == "ready" and incoming.get("status") != "ready":
        return current
    if _coverage_received(incoming) == _coverage_received(current) and _board_richness(incoming) > _board_richness(current):
        return incoming
    if current.get("has_institutions") and not incoming.get("has_institutions"):
        return current
    if (current.get("coverage") or {}).get("trustworthy") and not (incoming.get("coverage") or {}).get("trustworthy"):
        return current
    if _coverage_received(incoming) < _coverage_received(current):
        kept = dict(current)
        notes = [
            note
            for note in (kept.get("notes") or [])
            if not str(note).startswith(KEPT_BOARD_NOTE_PREFIX)
        ]
        notes.append(
            f"這次更新讀到的檔數比較少（{ _coverage_received(incoming) } / { _coverage_received(current) }），"
            f"仍顯示 {kept.get('generated_at')} 的資料，沒有改成比較不完整的結果。"
        )
        kept["notes"] = unique_notes(notes)
        kept["refresh_kept"] = True
        return kept
    if (
        not incoming_close
        and current.get("quote_time")
        and incoming.get("quote_time")
        and incoming.get("quote_time") < current.get("quote_time")
        and incoming.get("quote_time") != "收盤"
    ):
        return current
    return incoming


def _write_sector_snapshot(payload: dict) -> None:
    if not payload.get("rankings_valid"):
        return
    previous = _read_sector_snapshot()
    chosen = choose_snapshot(previous, payload)
    if chosen is not payload:
        return
    SECTOR_LAST.parent.mkdir(parents=True, exist_ok=True)
    try:
        SECTOR_LAST.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass


def loading_payload(error: str = "") -> dict:
    with _BOARD_LOCK:
        progress = dict(_BOARD.get("progress") or {})
        stage = _BOARD.get("stage") or "starting"
        started = _BOARD.get("started_at") or datetime.now(TW_TZ).strftime("%Y-%m-%d %H:%M:%S")
        status = "error" if error else "loading"
    notes = [
        "正在讀取全市場資料。"
        f"上市 {progress.get('listed_received', 0)} / {progress.get('listed_expected', 0)}，"
        f"上櫃 {progress.get('otc_received', 0)} / {progress.get('otc_expected', 0)}。"
    ]
    if error:
        notes.append(f"讀取失敗：{error}")
    return {
        "market": "tw",
        "status": status,
        "stage": stage,
        "progress": progress,
        "generated_at": started,
        "quote_date": "",
        "quote_time": "",
        "live": False,
        "progress_ratio": 0,
        "rankings_valid": False,
        "rankings_provisional": False,
        "coverage": {
            "requested": progress.get("expected") or 0,
            "received": progress.get("received") or 0,
            "listed_requested": progress.get("listed_expected") or 0,
            "listed_received": progress.get("listed_received") or 0,
            "otc_requested": progress.get("otc_expected") or 0,
            "otc_received": progress.get("otc_received") or 0,
            "ratio": 0,
            "trustworthy": False,
            "provisional": False,
        },
        "total_value": None,
        "up": None,
        "down": None,
        "notes": notes,
        "sectors": [],
        "themes": [],
        "history_days": 0,
        "history_dates": [],
        "error": error,
    }


def _refresh_sectors_background() -> None:
    global _REFRESHING
    try:
        payload = build_tw_sectors()
        with _BOARD_LOCK:
            current = _BOARD.get("payload")
        chosen = complete_board(choose_snapshot(current if current and current.get("sectors") else None, payload) or payload)
        chosen = apply_same_day_institutions(chosen) or chosen
        chosen = _keep_same_day_sections(current, chosen) or chosen
        chosen["notes"] = unique_notes(chosen.get("notes") or [])
        _publish_board(chosen)
        _schedule_missing_market_retry(chosen)
        if not chosen.get("live") and not chosen.get("has_institutions"):
            retry_missing_institutions(chosen.get("quote_date") or "")
        if chosen.get("sections_pending") or not _section_ready(chosen.get("position")) or not _section_ready(chosen.get("futures")) or not _section_ready(chosen.get("session_view")):
            _start_section_refresh(chosen.get("quote_date") or "")
    except Exception as exc:
        print(f"[tw] background refresh failed: {exc}")
        with _BOARD_LOCK:
            _BOARD["status"] = "error"
            _BOARD["error"] = str(exc)
            if _BOARD.get("payload"):
                failed = dict(_BOARD["payload"])
                failed["status"] = "error"
                failed["error"] = str(exc)
                notes = list(failed.get("notes") or [])
                notes.append(f"背景更新失敗：{exc}")
                failed["notes"] = notes
                _BOARD["payload"] = failed
    finally:
        with _REFRESH_LOCK:
            _REFRESHING = False


_RETRY = {"delay": 30.0, "next_at": 0.0}
_SECTION_JOB = {"running": False, "delay": 15.0, "next_at": 0.0, "quote_date": ""}
_SECTION_LOCK = threading.Lock()


def _board_sections_pending(payload: dict | None) -> bool:
    if not payload:
        return False
    return any(
        not _section_ready(payload.get(key))
        for key in ("position", "futures", "session_view")
    )


def _apply_board_sections(quote_date: str, updates: dict) -> None:
    with _BOARD_LOCK:
        current = _BOARD.get("payload")
        if not current or current.get("quote_date") != quote_date:
            return
        updated = dict(current)
        for key in ("position", "futures", "session_view"):
            if key in updates:
                updated[key] = updates[key]
        notes = [
            note
            for note in (updated.get("notes") or [])
            if note not in {"持股水位讀取中。"}
        ]
        if _section_ready(updated.get("position")):
            notes = [note for note in notes if "持股水位暫時讀不到" not in str(note) and "加權指數日線暫時讀不到" not in str(note)]
        updated["notes"] = unique_notes(notes)
        updated["sections_pending"] = _board_sections_pending(updated)
        chosen = complete_board(updated)
        _BOARD["payload"] = chosen
        _BOARD["status"] = "ready"
        _BOARD["error"] = ""
        _BOARD["updated_at"] = chosen.get("generated_at")
    CACHE._items["tw:sectors"] = (__import__("time").time(), chosen)
    _write_sector_snapshot(chosen)


def _refresh_board_sections(quote_date: str) -> bool:
    notes: list[str] = []
    updates = {}
    quotes = dict((_LAST_BUILD.get("quotes") or {}) if _LAST_BUILD.get("quote_date") == quote_date else {})
    try:
        position = _position_or_note(notes, _live_index(), quote_date)
    except Exception:
        position = None
    with _BOARD_LOCK:
        current = dict(_BOARD.get("payload") or {})
    if _section_ready(position):
        updates["position"] = position
        _remember_position(quote_date, position, position.get("as_of") or "")
    elif current.get("quote_date") == quote_date and _section_ready(current.get("position")):
        updates["position"] = current.get("position")
    else:
        updates["position"] = failed_position("持股水位暫時讀不到。")
    try:
        futures = _futures_or_note(notes)
    except Exception:
        futures = None
    if _section_ready(futures):
        updates["futures"] = futures
    elif current.get("quote_date") == quote_date and _section_ready(current.get("futures")):
        updates["futures"] = current.get("futures")
    else:
        updates["futures"] = failed_futures("期貨法人資料暫時讀不到。")
    try:
        session_view = build_session_view(quotes, notes) if quotes else None
    except Exception:
        session_view = None
    if _section_ready(session_view):
        updates["session_view"] = session_view
    elif current.get("quote_date") == quote_date and _section_ready(current.get("session_view")):
        updates["session_view"] = current.get("session_view")
    else:
        updates["session_view"] = failed_session("開盤前後資料暫時讀不到。")
    _apply_board_sections(quote_date, updates)
    with _BOARD_LOCK:
        current = _BOARD.get("payload") or {}
    return current.get("quote_date") == quote_date and not _board_sections_pending(current) and all(
        _section_ready(current.get(key)) for key in ("position", "futures", "session_view")
    )


def _start_section_refresh(quote_date: str) -> None:
    if not quote_date:
        return
    now = __import__("time").time()
    with _SECTION_LOCK:
        if _SECTION_JOB["running"]:
            return
        if _SECTION_JOB.get("quote_date") == quote_date and now < float(_SECTION_JOB.get("next_at") or 0):
            return
        _SECTION_JOB["running"] = True
        _SECTION_JOB["quote_date"] = quote_date

    def _run():
        try:
            done = _refresh_board_sections(quote_date)
            with _SECTION_LOCK:
                if done:
                    _SECTION_JOB["delay"] = 15.0
                    _SECTION_JOB["next_at"] = 0.0
                else:
                    delay = float(_SECTION_JOB.get("delay") or 15.0)
                    _SECTION_JOB["next_at"] = __import__("time").time() + delay
                    _SECTION_JOB["delay"] = min(delay * 2, 180.0)
        finally:
            with _SECTION_LOCK:
                _SECTION_JOB["running"] = False
        with _BOARD_LOCK:
            current = _BOARD.get("payload") or {}
        if current.get("quote_date") == quote_date and not all(_section_ready(current.get(key)) for key in ("position", "futures", "session_view")):
            delay = float(_SECTION_JOB.get("delay") or 15.0)
            def _later():
                __import__("time").sleep(delay)
                _start_section_refresh(quote_date)
            threading.Thread(target=_later, daemon=True).start()

    threading.Thread(target=_run, daemon=True).start()


def _official_otc_arrived() -> None:
    _start_refresh()


def _schedule_missing_market_retry(payload: dict) -> None:
    coverage = payload.get("coverage") or {}
    missing_otc = (coverage.get("otc_received") or 0) < max(1, int((coverage.get("otc_requested") or 0) * 0.75))
    missing_listed = (coverage.get("listed_received") or 0) < max(1, int((coverage.get("listed_requested") or 0) * 0.75))
    if not missing_otc and not missing_listed:
        _RETRY["delay"] = 30.0
        return
    now = __import__("time").time()
    if now < _RETRY["next_at"]:
        return
    delay = _RETRY["delay"]
    _RETRY["next_at"] = now + delay
    _RETRY["delay"] = min(delay * 2, 180.0)

    def _later():
        __import__("time").sleep(delay)
        _start_refresh()

    threading.Thread(target=_later, daemon=True).start()


def _start_refresh() -> bool:
    global _REFRESHING
    with _REFRESH_LOCK:
        if _REFRESHING:
            return False
        _REFRESHING = True
    with _BOARD_LOCK:
        ready = _BOARD.get("payload")
        if not (ready and ready.get("status") == "ready" and ready.get("quote_date")):
            _BOARD["status"] = "loading"
        _BOARD["error"] = ""
        _BOARD["started_at"] = datetime.now(TW_TZ).strftime("%Y-%m-%d %H:%M:%S")
        _BOARD["stage"] = "starting"
    threading.Thread(target=_refresh_sectors_background, daemon=True).start()
    return True


def _after_close_complete(payload: dict | None) -> bool:
    if not payload or payload.get("status") != "ready" or payload.get("live"):
        return False
    if not _after_close_now():
        return False
    if payload.get("quote_date") != datetime.now(TW_TZ).date().isoformat():
        return False
    coverage = payload.get("coverage") or {}
    quotes_ok = bool(coverage.get("trustworthy")) and coverage.get("otc_source") == "official_close"
    return bool(payload.get("has_institutions") and quotes_ok and payload.get("quote_time") == "收盤")


def adopt_published_snapshot(payload: dict) -> dict:
    """Show a validated published board immediately and refresh in the background."""
    from board_snapshot import prepare_snapshot_board

    today = datetime.now(TW_TZ).date().isoformat()
    board = complete_board(prepare_snapshot_board(payload, today, not _after_close_now()))
    if _section_ready(board.get("position")):
        _remember_position(board.get("quote_date") or "", board.get("position"), board.get("generated_at") or "")
    with _BOARD_LOCK:
        _BOARD["payload"] = board
        _BOARD["status"] = "ready"
        _BOARD["error"] = ""
        _BOARD["updated_at"] = board.get("generated_at")
    CACHE._items["tw:sectors"] = (__import__("time").time(), board)
    _start_refresh()
    return board


def _maybe_revise_institutions(day_iso: str) -> None:
    from tw_data import institutions_revision_due, refresh_revised_institutions

    if not institutions_revision_due(day_iso):
        return

    def _run():
        try:
            if refresh_revised_institutions(day_iso):
                _on_institutions_ready(day_iso)
        except Exception as exc:
            print(f"[tw] institution revision failed: {exc}")

    threading.Thread(target=_run, daemon=True).start()


def get_tw_sectors() -> dict:
    fresh = CACHE._fresh("tw:sectors", LIVE_TTL)
    if fresh and _after_close_complete(fresh[1]):
        _maybe_revise_institutions(fresh[1].get("quote_date") or "")
        return fresh[1]
    if fresh:
        return fresh[1]
    with _BOARD_LOCK:
        current = _BOARD.get("payload")
        status = _BOARD.get("status")
        error = _BOARD.get("error") or ""
    if current and current.get("quote_date") and current.get("sectors"):
        age_ok = CACHE._fresh("tw:sectors", LIVE_TTL)
        if (age_ok or _after_close_complete(current)) and status == "ready" and current.get("status") == "ready":
            if not current.get("has_institutions") and not current.get("live"):
                retry_missing_institutions(current.get("quote_date") or "")
            return complete_board(current)
        if current.get("status") != "ready":
            return complete_board(current)
        _start_refresh()
        kept = dict(current)
        kept["refreshing"] = True
        kept["status"] = "ready"
        notes = list(kept.get("notes") or [])
        notes.insert(0, f"仍顯示 {kept.get('generated_at')} 的資料，背景正在更新。這不是比較新的行情。")
        kept["notes"] = unique_notes(notes)
        return complete_board(kept)
    if status == "error" and error and not current:
        return loading_payload(error)
    _start_refresh()
    if current and current.get("quote_date"):
        partial = dict(current)
        partial["status"] = "loading"
        return partial
    if status == "error" and error:
        return loading_payload(error)
    return complete_board(loading_payload())


set_institution_hook(_on_institutions_ready)
