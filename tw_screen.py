"""Taiwan institutional-flow watchlist built from official end-of-day data."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime

from common import CACHE, NETWORK_ERRORS, TW_TZ
from tw_data import (
    latest_margin_day,
    load_inst_streaks,
    load_institutions,
    institution_snapshot,
    load_listed,
    load_listed_institutions,
    load_margin_history,
    load_otc,
    load_otc_institutions,
    load_session,
    load_themes,
    recent_days,
)

CACHE_SECONDS = 180
MIN_TRADE_VALUE = 100_000_000
MAX_GAIN = 9.5


def blank_flow() -> dict:
    return {
        "foreign_shares": None,
        "trust_shares": None,
        "dealer_shares": None,
        "inst_shares": None,
    }


def attach_flow(rows: list[dict], institutions: dict[str, dict]) -> None:
    for row in rows:
        flow = institutions.get(row["code"])
        if flow:
            row.update(flow)
            row["inst_value"] = flow["inst_shares"] * row["close"]
        else:
            row.update(blank_flow())
            row["inst_value"] = None


def reasons_for(row: dict, aligned: bool) -> list[str]:
    reasons = [f"成交金額 {row['trade_value'] / 1e8:.2f} 億"]
    if aligned and row["inst_shares"] is not None:
        if row["foreign_shares"] > 0 and row["trust_shares"] > 0:
            reasons.append("外資與投信同向買超")
        elif row["foreign_shares"] > 0:
            reasons.append("外資買超")
        elif row["trust_shares"] > 0:
            reasons.append("投信買超")
        reasons.append(f"三大法人估計 {row['inst_value'] / 1e8:.2f} 億")
    reasons.append(f"漲幅 {row['change_pct']:.2f}%")
    return reasons


def is_suitable(row: dict) -> bool:
    return (
        row["trade_value"] >= MIN_TRADE_VALUE
        and row["inst_shares"] is not None
        and row["inst_shares"] > 0
        and (row["foreign_shares"] > 0 or row["trust_shares"] > 0)
        and 0 < row["change_pct"] < MAX_GAIN
    )


def is_intraday_candidate(row: dict) -> bool:
    return row["trade_value"] >= MIN_TRADE_VALUE and 0.5 <= row["change_pct"] < MAX_GAIN


def is_caution(row: dict) -> bool:
    return (
        row["inst_shares"] is not None
        and row["inst_shares"] > 0
        and row["change_pct"] < 0
        and row["trade_value"] >= MIN_TRADE_VALUE
    )


def risk_flags(row: dict) -> list[str]:
    flags = []
    change = row.get("change_pct")
    if change is not None and change >= 7:
        flags.append("漲幅已高，接近這份名單的上限")
    if change is not None and change < 0:
        flags.append("今天收盤是下跌")
    if row.get("inst_shares") is None:
        flags.append("法人資料尚未公布，隔日開盤價格可能已經變動")
    if row.get("margin_share") is not None and row["margin_share"] >= 20:
        flags.append("融資增加占成交比重偏高")
    return flags


def public_row(row: dict, aligned: bool, streak: dict | None = None) -> dict:
    st = streak or {}
    reasons = reasons_for(row, aligned and row["inst_shares"] is not None)
    if st.get("inst_streak", 0) >= 2:
        reasons.insert(0, f"三大法人連買 {st['inst_streak']} 天")
    flags = risk_flags(row)
    return {
        "code": row["code"],
        "name": row["name"],
        "market": row["market"],
        "close": round(row["close"], 2),
        "change_pct": round(row["change_pct"], 2),
        "trade_value": round(row["trade_value"]),
        "foreign_shares": row["foreign_shares"],
        "trust_shares": row["trust_shares"],
        "dealer_shares": row["dealer_shares"],
        "inst_shares": row["inst_shares"],
        "inst_value": None if row["inst_value"] is None else round(row["inst_value"]),
        "inst_streak": st.get("inst_streak", 0),
        "foreign_streak": st.get("foreign_streak", 0),
        "trust_streak": st.get("trust_streak", 0),
        "reasons": reasons,
        "risks": flags,
    }


def build_report() -> dict:
    errors = []
    listed_date, listed = None, []
    for day in recent_days():
        try:
            listed_date, listed = load_listed(day)
            break
        except NETWORK_ERRORS as exc:
            errors.append(f"上市 {day.isoformat()}: {exc}")
    if not listed:
        raise RuntimeError("讀不到上市行情。" + " ".join(errors[-2:]))

    otc_note = ""
    inst_date = None
    institutions = {}
    inst_error = ""
    day = date.fromisoformat(listed_date)
    otc = []
    with ThreadPoolExecutor(max_workers=4) as pool:
        otc_f = pool.submit(lambda: CACHE.get(f"tw:otc:{listed_date}", 1800, load_otc))
        listed_inst_f = pool.submit(load_listed_institutions, day)
        otc_inst_f = pool.submit(load_otc_institutions, day)
        streaks_f = pool.submit(lambda: CACHE.get(f"tw:streaks:{listed_date}", 6 * 3600, lambda: load_inst_streaks(listed_date)))
        margin_f = pool.submit(lambda: CACHE.get(f"tw:margin:{listed_date}", 1800, build_margin_watch))
        try:
            otc_date, otc = otc_f.result()
            if otc_date != listed_date:
                otc = []
                otc_note = f"上櫃公開行情是 {otc_date}，與上市 {listed_date} 不同，這次先不併入。"
        except NETWORK_ERRORS:
            otc = []
            otc_note = "櫃買中心暫時沒有回應，這次只列上市股票。"
        try:
            listed_inst_date, listed_inst = listed_inst_f.result()
            if listed_inst_date == listed_date:
                institutions.update(listed_inst)
                inst_date = listed_inst_date
            if otc:
                otc_inst_date, otc_inst = otc_inst_f.result()
                if otc_inst_date == listed_date:
                    institutions.update(otc_inst)
        except NETWORK_ERRORS as exc:
            inst_error = str(exc)
        streaks = streaks_f.result()
        try:
            margin_rows, margin_date, margin_note = margin_f.result()
        except NETWORK_ERRORS as exc:
            margin_rows, margin_date, margin_note = [], None, f"融資資料暫時讀不到（{exc}）"

    rows = listed + otc
    attach_flow(rows, institutions)
    aligned = inst_date == listed_date and bool(institutions)

    if aligned:
        suitable = [public_row(row, True, streaks.get(row["code"])) for row in rows if is_suitable(row)]
        suitable.sort(key=lambda row: row["inst_value"] if row["inst_value"] is not None else float("-inf"), reverse=True)
        mode = "aligned"
        headline = "收盤後候選名單：法人買超，而且股價還在漲、成交金額夠大。排序依法人買超金額估計，不是預期報酬。"
    else:
        suitable = [public_row(row, False, streaks.get(row["code"])) for row in rows if is_intraday_candidate(row)]
        suitable.sort(key=lambda row: row["trade_value"], reverse=True)
        for row in suitable:
            row["reasons"] = [
                f"成交金額 {row['trade_value'] / 1e8:.2f} 億",
                f"漲幅 {row['change_pct']:.2f}%",
                "法人買賣超尚未公布，這列只代表成交金額集中",
            ]
        mode = "intraday"
        headline = "法人資料還沒對上這一天，目前只依成交金額與漲幅篩。"
        if inst_error:
            headline += f"（{inst_error}）"

    hot = [public_row(row, aligned, streaks.get(row["code"])) for row in sorted(rows, key=lambda item: item["trade_value"], reverse=True)[:20]]
    caution = [public_row(row, True, streaks.get(row["code"])) for row in rows if is_caution(row)]
    caution.sort(key=lambda row: row["inst_value"] if row["inst_value"] is not None else float("-inf"), reverse=True)
    streak_rows = [
        public_row(row, aligned, streaks.get(row["code"]))
        for row in rows
        if (streaks.get(row["code"]) or {}).get("inst_streak", 0) >= 3 and row["trade_value"] >= MIN_TRADE_VALUE
    ]
    streak_rows.sort(key=lambda r: (r["inst_streak"], r["inst_value"] if r["inst_value"] is not None else float("-inf"), r["trade_value"]), reverse=True)
    return {
        "generated_at": datetime.now(TW_TZ).strftime("%Y-%m-%d %H:%M"),
        "quote_date": listed_date,
        "inst_date": inst_date,
        "mode": mode,
        "headline": headline,
        "otc_note": otc_note,
        "rules": [
            "普通股 4 碼，不含 ETF 與權證",
            "成交金額至少 1 億元",
            "三大法人合計買超，且外資或投信至少一方買超",
            "股價上漲，漲幅低於 9.5%",
            "依法人買賣超股數乘上收盤價排序，不是依預期報酬",
        ],
        "market": {
            "listed_value": round(sum(row["trade_value"] for row in listed)),
            "otc_value": round(sum(row["trade_value"] for row in otc)),
            "suitable_count": len(suitable),
            "streak_count": len(streak_rows),
        },
        "suitable": suitable[:40],
        "streaks": streak_rows[:40],
        "hot": hot,
        "caution": caution[:15],
        "margin": margin_rows,
        "margin_date": margin_date,
        "margin_note": margin_note,
    }


MARGIN_MIN_LOTS = 1000
MARGIN_MIN_SHARE = 0.10
MARGIN_AVG_FLOOR = 20


def _theme_names() -> dict[str, list[str]]:
    try:
        book = CACHE.get("tw:themes", 6 * 3600, load_themes)
    except NETWORK_ERRORS:
        return {}
    names: dict[str, list[str]] = {}
    for theme in book.get("themes") or []:
        for code in theme.get("members") or {}:
            names.setdefault(code, []).append(theme["name"])
    return names


def build_margin_watch() -> tuple[list[dict], str | None, str]:
    latest = latest_margin_day()
    if not latest:
        return [], None, "融資餘額暫時讀不到。"
    margin_date = latest["date"]
    session = load_session(date.fromisoformat(margin_date))
    if not session:
        return [], margin_date, "融資已公布，但這天的成交資料讀不到，無法計算占成交比例。"
    history = load_margin_history(margin_date, 20)
    load_institutions(margin_date)
    institutions = dict(institution_snapshot(margin_date).get("flows") or {})
    themes = _theme_names()
    changes = {}
    try:
        listed_date, listed_rows = load_listed(date.fromisoformat(margin_date))
        if listed_date == margin_date:
            changes.update({row["code"]: row["change_pct"] for row in listed_rows})
    except NETWORK_ERRORS:
        pass
    try:
        otc_date, otc_rows = load_otc()
        if otc_date == margin_date:
            changes.update({row["code"]: row["change_pct"] for row in otc_rows})
    except NETWORK_ERRORS:
        pass
    rows = []
    for code, item in latest["rows"].items():
        change = item["change"]
        close = (session.get("closes") or {}).get(code)
        value = (session.get("values") or {}).get(code)
        if change <= 0 or not close or not value:
            continue
        volume_lots = value / close / 1000
        if volume_lots < MARGIN_MIN_LOTS:
            continue
        share = change / volume_lots
        if share < MARGIN_MIN_SHARE:
            continue
        past = []
        for day in history:
            prev = (day.get("rows") or {}).get(code)
            if prev:
                past.append(prev["change"])
        avg = round(sum(past) / len(past), 1) if len(past) >= 10 else None
        multiple = round(change / avg, 1) if avg is not None and avg >= MARGIN_AVG_FLOOR else None
        flow = institutions.get(code) or {}
        rows.append({
            "code": code,
            "name": item["name"],
            "market": item["market"],
            "close": round(close, 2),
            "change_pct": None if code not in changes else round(changes[code], 2),
            "margin_change": round(change),
            "volume_lots": round(volume_lots),
            "margin_share": round(share * 100, 1),
            "margin_balance": round(item["balance"]),
            "margin_avg20": avg,
            "margin_multiple": multiple,
            "foreign_shares": flow.get("foreign_shares"),
            "trust_shares": flow.get("trust_shares"),
            "themes": "、".join((themes.get(code) or [])[:3]),
        })
    rows.sort(key=lambda row: row["margin_share"], reverse=True)
    note = "" if latest.get("otc") else "上櫃融資這次沒有併入。"
    if len(history) < 10:
        note = (note + " " if note else "") + "前 20 日融資平均還在補齊，倍數先不標。"
    return rows[:40], margin_date, note.strip()


def get_report() -> dict:
    return CACHE.get("tw:screen", CACHE_SECONDS, build_report)
