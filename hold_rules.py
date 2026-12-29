"""Pre-registered mid/long-term business checks. Missing data never passes."""

from __future__ import annotations

REVENUE_SCALE_USD = 500_000_000
REVENUE_TINY_USD = 50_000_000
GROWTH_MIN = 0.0
DILUTION_1Y_MAX = 0.05
DILUTION_3Y_MAX = 0.15
DILUTION_1Y_FLAG = 0.15
DILUTION_3Y_FLAG = 0.40
NET_DEBT_OCF_MAX = 3.0
RUNWAY_YEARS_MIN = 3.0
RUNWAY_YEARS_FLAG = 2.0
PS_MAX = 12.0
PS_GROWTH_MAX = 25.0
PS_GROWTH_MIN = 0.15
PS_HISTORY_MULT = 2.5
BANK_SIC = range(6000, 6500)

CHECK_ORDER = (
    "revenue_scale",
    "revenue_growth",
    "operating_cash",
    "free_cash",
    "profitability",
    "dilution_1y",
    "dilution_3y",
    "debt_cash",
    "runway",
    "valuation",
    "trend",
)

CHECK_LABELS = {
    "revenue_scale": "營收規模",
    "revenue_growth": "營收成長",
    "operating_cash": "營業現金流",
    "free_cash": "自由現金流",
    "profitability": "獲利",
    "dilution_1y": "一年稀釋",
    "dilution_3y": "三年稀釋",
    "debt_cash": "負債與現金",
    "runway": "現金跑道",
    "valuation": "估值",
    "trend": "價格趨勢",
}


def _check(check_id: str, status: str, value, period: str, detail: str) -> dict:
    return {
        "id": check_id,
        "label": CHECK_LABELS[check_id],
        "status": status,
        "value": value,
        "period": period or "",
        "detail": detail,
    }


def _missing(check_id: str, period: str, reason: str) -> dict:
    return _check(check_id, "nodata", None, period, reason)


def is_financial(sic) -> bool:
    try:
        code = int(sic)
    except (TypeError, ValueError):
        return False
    return code in BANK_SIC


def evaluate(metrics: dict) -> dict:
    """Return checks, bucket, and one plain sentence. Does not invent missing numbers."""
    period = metrics.get("period") or ""
    if metrics.get("not_applicable") or is_financial(metrics.get("sic")):
        checks = [_check(cid, "na", None, period, "銀行、保險或證券商要用另一套看法，這裡標成不適用。") for cid in CHECK_ORDER]
        return _result(metrics, checks, "na", "這是銀行、保險或證券相關公司，這頁的現金與負債檢查不適用。")

    if metrics.get("insufficient"):
        reason = metrics.get("insufficient_reason") or "財報資料不足，不能判斷。"
        checks = [_missing(cid, period, reason) for cid in CHECK_ORDER]
        return _result(metrics, checks, "nodata", reason)

    checks = [
        _revenue_scale(metrics, period),
        _revenue_growth(metrics, period),
        _positive(metrics, period, "operating_cash", "ocf_ttm", "近十二個月營業現金流"),
        _positive(metrics, period, "free_cash", "fcf_ttm", "近十二個月自由現金流"),
        _profitability(metrics, period),
        _dilution(metrics, period, "dilution_1y", "dilution_1y", DILUTION_1Y_MAX, "一年"),
        _dilution(metrics, period, "dilution_3y", "dilution_3y", DILUTION_3Y_MAX, "三年"),
        _debt_cash(metrics, period),
        _runway(metrics, period),
        _valuation(metrics, period),
        _trend(metrics, period),
    ]
    risk_reasons = _risk_reasons(metrics)
    dilution_reasons = _dilution_reasons(metrics)
    missing = [c for c in checks if c["status"] == "nodata"]
    failed = [c for c in checks if c["status"] == "fail"]

    if risk_reasons:
        bucket = "risk"
        sentence = "；".join(risk_reasons) + "。"
    elif dilution_reasons:
        bucket = "dilution"
        sentence = "；".join(dilution_reasons) + "。"
    elif missing:
        bucket = "nodata"
        sentence = "有檢查缺少資料，不能當成通過：" + "、".join(c["label"] for c in missing) + "。"
    elif not failed:
        bucket = "pass"
        sentence = "營收、現金流、獲利、稀釋、負債與價格位置都符合事先訂好的條件，仍要自己再讀財報。"
    elif len(failed) == 1:
        bucket = "near"
        sentence = f"只差「{failed[0]['label']}」這一項：{failed[0]['detail']}"
    else:
        bucket = "other"
        sentence = "未通過：" + "、".join(c["label"] for c in failed) + "。"
    return _result(metrics, checks, bucket, sentence)


def _result(metrics: dict, checks: list[dict], bucket: str, sentence: str) -> dict:
    return {
        "ticker": metrics.get("ticker"),
        "name": metrics.get("name"),
        "bucket": bucket,
        "sentence": sentence,
        "checks": checks,
        "period": metrics.get("period") or "",
        "filed": metrics.get("filed") or "",
        "price_date": metrics.get("price_date") or "",
        "currency": metrics.get("currency") or "USD",
        "in_universe": bool(metrics.get("in_universe")),
        "foreign": bool(metrics.get("foreign")),
        "sources": metrics.get("sources") or [],
        "revenue_ttm": metrics.get("revenue_ttm"),
        "revenue_yoy": metrics.get("revenue_yoy"),
        "ocf_ttm": metrics.get("ocf_ttm"),
        "fcf_ttm": metrics.get("fcf_ttm"),
        "net_income_ttm": metrics.get("net_income_ttm"),
        "dilution_1y": metrics.get("dilution_1y"),
        "price": metrics.get("price"),
        "ps": metrics.get("ps"),
    }


def _revenue_scale(metrics, period):
    value = metrics.get("revenue_ttm")
    if metrics.get("revenue_needs_check"):
        return _missing("revenue_scale", period, "營收期間前後不一致，需要再核對，不能當成通過。")
    if value is None:
        return _missing("revenue_scale", period, "沒有近十二個月營收。")
    ok = value >= REVENUE_SCALE_USD
    return _check(
        "revenue_scale",
        "pass" if ok else "fail",
        value,
        period,
        f"近十二個月營收 {value/1e8:.1f} 億美元，門檻是 5 億美元。",
    )


def _revenue_growth(metrics, period):
    value = metrics.get("revenue_yoy")
    if metrics.get("revenue_needs_check"):
        return _missing("revenue_growth", period, "營收期間前後不一致，需要再核對，不能當成通過。")
    if value is None:
        return _missing("revenue_growth", period, "沒有可比較的前一段十二個月營收。")
    ok = value >= GROWTH_MIN
    return _check(
        "revenue_growth",
        "pass" if ok else "fail",
        value,
        period,
        f"近十二個月營收年增 {value*100:.1f}%。",
    )


def _positive(metrics, period, check_id, key, label):
    value = metrics.get(key)
    if value is None:
        return _missing(check_id, period, f"沒有{label}。")
    ok = value > 0
    return _check(check_id, "pass" if ok else "fail", value, period, f"{label} {value/1e8:.1f} 億美元。")


def _profitability(metrics, period):
    income = metrics.get("net_income_ttm")
    prior = metrics.get("net_income_prior")
    ocf = metrics.get("ocf_ttm")
    revenue = metrics.get("revenue_ttm")
    if income is None:
        return _missing("profitability", period, "沒有近十二個月淨利。")
    if income > 0:
        return _check("profitability", "pass", income, period, f"近十二個月淨利 {income/1e8:.1f} 億美元。")
    improved = (
        prior is not None
        and ocf is not None
        and ocf > 0
        and revenue is not None
        and revenue >= REVENUE_SCALE_USD
        and income > prior
    )
    if improved:
        return _check(
            "profitability",
            "pass",
            income,
            period,
            f"近十二個月仍虧 {abs(income)/1e8:.1f} 億美元，但虧損比前一段縮小，而且營業現金流為正。",
        )
    if prior is None or ocf is None:
        return _missing("profitability", period, "淨利為負，又缺少前期淨利或營業現金流，不能判斷是否改善。")
    return _check("profitability", "fail", income, period, f"近十二個月淨損 {abs(income)/1e8:.1f} 億美元，也沒有同時看到虧損縮小與營業現金流為正。")


def _dilution(metrics, period, check_id, key, limit, label):
    value = metrics.get(key)
    if metrics.get("share_needs_check"):
        return _missing(check_id, period, f"{label}股數變化需要再核對，不能當成通過。")
    if value is None:
        return _missing(check_id, period, f"沒有拆股還原後的{label}股數變化。")
    ok = value <= limit
    return _check(
        check_id,
        "pass" if ok else "fail",
        value,
        period,
        f"拆股還原後，{label}股數變化 {value*100:.1f}%。",
    )


def _funds(metrics):
    if metrics.get("liquid_needs_check"):
        return None
    if metrics.get("liquid_funds") is not None:
        return metrics.get("liquid_funds")
    return metrics.get("cash")


def _debt_result(funds, debt, ocf, period, cash_only):
    label = "現金" if cash_only else "流動資金"
    note = "這裡只計現金。" if cash_only else ""
    if funds is None or debt is None:
        return _missing("debt_cash", period, "沒有流動資金或附息負債。")
    if funds >= debt:
        return _check("debt_cash", "pass", funds - debt, period, f"{label} {funds/1e8:.1f} 億美元，附息負債 {debt/1e8:.1f} 億美元，{label}足以覆蓋。{note}")
    if ocf is None:
        return _missing("debt_cash", period, f"{label}少於附息負債，又沒有營業現金流可算淨負債倍數。")
    if ocf <= 0:
        return _check("debt_cash", "fail", debt - funds, period, f"淨負債 {((debt-funds)/1e8):.1f} 億美元，而且營業現金流不是正的。{note}")
    ratio = (debt - funds) / ocf
    ok = ratio <= NET_DEBT_OCF_MAX
    return _check("debt_cash", "pass" if ok else "fail", ratio, period, f"淨負債約為營業現金流的 {ratio:.1f} 倍。{note}")


def _debt_cash(metrics, period):
    debt = metrics.get("debt")
    ocf = metrics.get("ocf_ttm")
    if metrics.get("liquid_needs_check"):
        cash_result = _debt_result(metrics.get("cash"), debt, ocf, period, True)
        if cash_result["status"] == "pass":
            return cash_result
        return _missing("debt_cash", period, "投資部位對不到現金同一天，而且只看現金也還不能通過，需要再核對。")
    return _debt_result(_funds(metrics), debt, ocf, period, False)


def _runway(metrics, period):
    fcf = metrics.get("fcf_ttm")
    ocf = metrics.get("ocf_ttm")
    funds = _funds(metrics)
    cash_date = metrics.get("cash_date") or period
    if fcf is None:
        return _missing("runway", cash_date, "沒有自由現金流，算不出跑道。")
    if fcf >= 0:
        return _check("runway", "pass", None, cash_date, "自由現金流不是負的，沒有在靠現金燒錢。")
    if ocf is not None and ocf > 0:
        return _check("runway", "pass", None, cash_date, "營業現金流為正，但資本支出很大，所以自由現金流是負的。這不代表公司快沒錢。")
    if metrics.get("liquid_needs_check"):
        cash = metrics.get("cash")
        if cash is not None and fcf and cash / abs(fcf) >= RUNWAY_YEARS_MIN:
            years = cash / abs(fcf)
            return _check("runway", "pass", years, cash_date, f"只計現金 {cash/1e8:.1f} 億美元，已足夠約 {years:.1f} 年。投資部位對不到同一天，但現金本身已達門檻。")
        return _missing("runway", cash_date, "投資部位對不到現金同一天，而且只看現金也不夠，跑道需要再核對。")
    if funds is None:
        return _missing("runway", cash_date, "自由現金流為負，但沒有流動資金餘額。")
    years = funds / abs(fcf) if fcf else None
    if years is None:
        return _missing("runway", cash_date, "燒錢速度無法計算。")
    ok = years >= RUNWAY_YEARS_MIN
    cash = metrics.get("cash")
    detail = f"流動資金 {funds/1e8:.1f} 億美元"
    if cash is not None:
        detail += f"（其中現金 {cash/1e8:.1f} 億美元）"
    detail += f"，以目前燒錢速度大約還能撐 {years:.1f} 年。"
    return _check("runway", "pass" if ok else "fail", years, cash_date, detail)


def _valuation(metrics, period):
    ps = metrics.get("ps")
    growth = metrics.get("revenue_yoy")
    if ps is None:
        return _missing("valuation", period, "沒有市值或營收，算不出股價營收比。")
    cheap = ps <= PS_MAX or (growth is not None and growth >= PS_GROWTH_MIN and ps <= PS_GROWTH_MAX)
    history = metrics.get("ps_median_3y")
    history_ok = True
    history_text = ""
    if history:
        history_ok = ps <= history * PS_HISTORY_MULT
        history_text = f" 自身近三年中位數約 {history:.1f} 倍。"
    ok = cheap and history_ok
    return _check("valuation", "pass" if ok else "fail", ps, period, f"股價營收比 {ps:.1f} 倍。{history_text}".strip())


def _trend(metrics, period):
    price = metrics.get("price")
    sma = metrics.get("sma200")
    price_date = metrics.get("price_date") or period
    if price is None or sma is None:
        return _missing("trend", price_date, "沒有足夠股價計算 200 日平均。")
    ok = price >= sma
    return _check("trend", "pass" if ok else "fail", price / sma - 1, price_date, f"收盤 {price:.2f}，200 日平均 {sma:.2f}。")


def _risk_reasons(metrics: dict) -> list[str]:
    reasons = []
    revenue = metrics.get("revenue_ttm")
    income = metrics.get("net_income_ttm")
    d1 = metrics.get("dilution_1y")
    d3 = metrics.get("dilution_3y")
    fcf = metrics.get("fcf_ttm")
    cash = metrics.get("cash")
    if revenue is not None and revenue < REVENUE_TINY_USD:
        reasons.append(f"近十二個月營收只有 {revenue/1e6:.1f} 百萬美元，規模還太小")
    if income is not None and income < 0 and d1 is not None and d1 > DILUTION_1Y_MAX:
        reasons.append("還在虧錢，而且一年內股數明顯增加，比較像靠增資撐住")
    profitable = income is not None and income > 0
    if not profitable and d1 is not None and d1 > DILUTION_1Y_FLAG:
        reasons.append(f"一年拆股還原股數增加 {d1*100:.0f}%，稀釋偏重")
    if not profitable and d3 is not None and d3 > DILUTION_3Y_FLAG:
        reasons.append(f"三年拆股還原股數增加 {d3*100:.0f}%，稀釋偏重")
    ocf = metrics.get("ocf_ttm")
    funds = metrics.get("liquid_funds") if metrics.get("liquid_funds") is not None else cash
    if fcf is not None and fcf < 0 and funds is not None and abs(fcf) > 0 and not (ocf is not None and ocf > 0) and not metrics.get("liquid_needs_check"):
        years = funds / abs(fcf)
        if years < RUNWAY_YEARS_FLAG:
            reasons.append(f"自由現金流為負，流動資金大約只夠 {years:.1f} 年")
    return reasons


def _dilution_reasons(metrics: dict) -> list[str]:
    income = metrics.get("net_income_ttm")
    if income is None or income <= 0:
        return []
    reasons = []
    d1 = metrics.get("dilution_1y")
    d3 = metrics.get("dilution_3y")
    if d1 is not None and d1 > DILUTION_1Y_FLAG:
        reasons.append(f"公司仍在獲利，但一年拆股還原股數增加 {d1*100:.0f}%，稀釋偏重")
    if d3 is not None and d3 > DILUTION_3Y_FLAG:
        reasons.append(f"公司仍在獲利，但三年拆股還原股數增加 {d3*100:.0f}%，稀釋偏重")
    return reasons
