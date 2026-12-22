"""Taiwan sector money flow: where today's trading value is moving, sector by sector."""

from __future__ import annotations

from datetime import datetime

from common import CACHE, NETWORK_ERRORS, TW_TZ
from tw_data import (
    EXCLUDED_INDUSTRIES,
    load_baseline,
    load_close_quotes,
    load_companies,
    load_inst_streaks,
    load_institutions,
    latest_night_tx,
    load_futures,
    load_history,
    load_index_quote,
    load_index_range,
    load_live_quotes,
    load_themes,
)

LIVE_TTL = 45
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
    inst_values = [s["inst_value"] for s in stocks if s["inst_value"] is not None]
    stocks = sorted(stocks, key=lambda s: s["value"], reverse=True)
    picks = [s for s in stocks if is_pick(s)]
    picks.sort(key=lambda s: ((s["rvol"] or 1.0) * s["value"]), reverse=True)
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
        "inst_value": sum(inst_values) if inst_values else None,
        "picks": [dict(s, reasons=pick_reasons(s)) for s in picks[:6]],
        "stocks": stocks[:STOCKS_PER_SECTOR],
    }
    sector["signal"] = classify(sector)
    for stock in sector["stocks"] + sector["picks"]:
        stock.pop("prev_value", None)
    return sector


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


def build_tw_sectors() -> dict:
    companies, notes = CACHE.get("tw:companies", 6 * 3600, load_companies)
    notes = list(notes)
    try:
        quotes, quote_date, quote_time, quote_notes = load_live_quotes(companies)
    except RuntimeError:
        quotes, quote_date, quote_time, quote_notes = load_close_quotes()
    notes += quote_notes
    baseline, base_date, base_notes = CACHE.get(f"tw:baseline:{quote_date}", 3600, lambda: load_baseline(quote_date))
    notes += base_notes
    progress, live = session_state(quote_date, quote_time)

    institutions: dict[str, dict] = {}
    if not live:
        institutions, inst_notes = CACHE.get(f"tw:inst:{quote_date}", 600, lambda: load_institutions(quote_date))
        notes += inst_notes
    streak_ref = quote_date if institutions else (base_date or quote_date)
    streaks = CACHE.get(f"tw:streaks:{streak_ref}", 6 * 3600, lambda: load_inst_streaks(streak_ref))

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
            "inst_streak": st.get("inst_streak", 0),
        }
        stocks_by_code[code] = stock
        groups.setdefault(info["industry"], []).append(stock)

    total_value = sum(stock["value"] for stock in stocks_by_code.values())
    comparable_today = sum(s["value"] for s in stocks_by_code.values() if s["prev_value"])
    comparable_prev = sum(s["prev_value"] for s in stocks_by_code.values() if s["prev_value"])
    has_baseline = comparable_today > 0 and comparable_prev > 0

    windows = []
    try:
        history = CACHE.get(f"tw:history:{quote_date}", 6 * 3600, lambda: load_history(quote_date, 10))
    except NETWORK_ERRORS as exc:
        history = []
        notes.append(f"近 10 日成交讀不到（{exc}）")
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
    if len(windows) < 10:
        notes.append(f"近況只取得 {len(windows)} 個交易日，拉桿最長看到第 {len(windows) or 1} 日。")
    else:
        notes.append("拉桿 1 到 10 日：今天的成交比重，減去那麼多個交易日前那一天的比重。盤中的今天還沒收完，天數愈短愈容易晃。")

    theme_groups: dict[str, list[dict]] = {}
    theme_as_of = ""
    try:
        theme_book = CACHE.get("tw:themes", 6 * 3600, load_themes)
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
    return {
        "market": "tw",
        "generated_at": datetime.now(TW_TZ).strftime("%Y-%m-%d %H:%M:%S"),
        "quote_date": quote_date,
        "quote_time": quote_time,
        "live": live,
        "progress": round(progress, 3),
        "base_date": base_date,
        "has_baseline": has_baseline,
        "has_institutions": bool(institutions),
        "total_value": total_value,
        "up": up_count,
        "down": down_count,
        "temperature": market_temperature(up_count, down_count, avg_pressure, inflow_n, outflow_n),
        "futures": _futures_or_note(notes),
        "session_view": build_session_view(quotes, notes),
        "notes": notes,
        "sectors": sectors,
        "themes": themes,
        "theme_as_of": theme_as_of,
        "history_days": len(windows),
        "history_dates": [window["date"] for window in windows],
    }


def get_tw_sectors() -> dict:
    return CACHE.get("tw:sectors", LIVE_TTL, build_tw_sectors)
