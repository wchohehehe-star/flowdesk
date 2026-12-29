"""SEC EDGAR facts and Yahoo prices for the US hold screen. Official filings only."""

from __future__ import annotations

import json
import time
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path
from statistics import median

from common import NETWORK_ERRORS, fetch_json

SEC_UA = "flowdesk/1.0 (public research; no personal data)"
ALLOWED_FORMS = {"10-K", "10-Q", "10-K/A", "10-Q/A"}
CACHE = Path(__file__).resolve().parent / ".cache" / "hold"
SEC_GAP = 0.13
_LAST_SEC = 0.0

REVENUE_CONCEPTS = (
    ("us-gaap", "RevenueFromContractWithCustomerExcludingAssessedTax"),
    ("us-gaap", "Revenues"),
    ("us-gaap", "SalesRevenueNet"),
    ("us-gaap", "RevenueFromContractWithCustomerIncludingAssessedTax"),
    ("ifrs-full", "Revenue"),
    ("ifrs-full", "RevenueFromContractsWithCustomers"),
)
INCOME_CONCEPTS = (
    ("us-gaap", "NetIncomeLoss"),
    ("us-gaap", "ProfitLoss"),
    ("ifrs-full", "ProfitLoss"),
    ("ifrs-full", "ProfitLossAttributableToOwnersOfParent"),
)
OCF_CONCEPTS = (
    ("us-gaap", "NetCashProvidedByUsedInOperatingActivities"),
    ("ifrs-full", "CashFlowsFromUsedInOperatingActivities"),
)
CAPEX_CONCEPTS = (
    ("us-gaap", "PaymentsToAcquirePropertyPlantAndEquipment"),
    ("us-gaap", "PaymentsToAcquireProductiveAssets"),
    ("ifrs-full", "PurchaseOfPropertyPlantAndEquipmentClassifiedAsInvestingActivities"),
)
CASH_CONCEPTS = (
    ("us-gaap", "CashAndCashEquivalentsAtCarryingValue"),
    ("us-gaap", "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents"),
    ("ifrs-full", "CashAndCashEquivalents"),
    ("ifrs-full", "Cash"),
)
SHORT_INVESTMENT_TAGS = (
    "ShortTermInvestments",
    "MarketableSecuritiesCurrent",
    "AvailableForSaleSecuritiesDebtSecuritiesCurrent",
    "DebtSecuritiesAvailableForSaleExcludingAccruedInterestCurrent",
    "AvailableForSaleSecuritiesCurrent",
)
LONG_INVESTMENT_TAGS = (
    "MarketableSecuritiesNoncurrent",
    "AvailableForSaleSecuritiesDebtSecuritiesNoncurrent",
    "DebtSecuritiesAvailableForSaleExcludingAccruedInterestNoncurrent",
    "LongTermInvestments",
)
TOTAL_INVESTMENT_TAGS = (
    "MarketableSecurities",
    "AvailableForSaleSecuritiesDebtSecurities",
    "DebtSecuritiesAvailableForSaleExcludingAccruedInterest",
)
INVESTMENT_TAGS = SHORT_INVESTMENT_TAGS + LONG_INVESTMENT_TAGS + TOTAL_INVESTMENT_TAGS
DEBT_CONCEPTS = (
    ("us-gaap", "LongTermDebt"),
    ("us-gaap", "LongTermDebtNoncurrent"),
    ("us-gaap", "LongTermDebtCurrent"),
    ("us-gaap", "DebtCurrent"),
    ("us-gaap", "ShortTermBorrowings"),
    ("us-gaap", "LongTermDebtAndCapitalLeaseObligations"),
    ("ifrs-full", "Borrowings"),
    ("ifrs-full", "LongtermBorrowings"),
    ("ifrs-full", "ShorttermBorrowings"),
)
SHARE_CONCEPTS = (
    ("dei", "EntityCommonStockSharesOutstanding"),
    ("us-gaap", "CommonStockSharesOutstanding"),
    ("us-gaap", "WeightedAverageNumberOfSharesOutstandingBasic"),
    ("ifrs-full", "NumberOfSharesOutstanding"),
    ("ifrs-full", "AdjustedWeightedAverageShares"),
)


def _cache_path(name: str) -> Path:
    CACHE.mkdir(parents=True, exist_ok=True)
    return CACHE / name


def sec_get(url: str, cache_name: str, max_age: float = 20 * 3600):
    path = _cache_path(cache_name)
    if path.exists() and time.time() - path.stat().st_mtime < max_age:
        return json.loads(path.read_text(encoding="utf-8"))
    global _LAST_SEC
    wait = SEC_GAP - (time.time() - _LAST_SEC)
    if wait > 0:
        time.sleep(wait)
    request = urllib.request.Request(url, headers={"User-Agent": SEC_UA, "Accept": "application/json"})
    with urllib.request.urlopen(request, timeout=40) as response:
        payload = json.load(response)
    _LAST_SEC = time.time()
    path.write_text(json.dumps(payload), encoding="utf-8")
    return payload


def load_exchange_tickers() -> list[dict]:
    payload = sec_get("https://www.sec.gov/files/company_tickers_exchange.json", "company_tickers_exchange.json", 7 * 86400)
    fields = payload.get("fields") or []
    rows = []
    for raw in payload.get("data") or []:
        item = dict(zip(fields, raw))
        ticker = str(item.get("ticker") or "").strip().upper()
        exchange = str(item.get("exchange") or "")
        if exchange not in {"Nasdaq", "NYSE", "NYSE American"}:
            continue
        if not ticker or any(ch in ticker for ch in "^/"):
            continue
        rows.append({"cik": int(item["cik"]), "ticker": ticker, "name": item.get("name") or ticker, "exchange": exchange})
    return rows


def load_public_float() -> dict[int, float]:
    for frame in ("CY2025Q2I", "CY2025Q4I", "CY2024Q2I", "CY2024Q4I"):
        try:
            payload = sec_get(
                f"https://data.sec.gov/api/xbrl/frames/dei/EntityPublicFloat/USD/{frame}.json",
                f"float_{frame}.json",
                7 * 86400,
            )
        except NETWORK_ERRORS:
            continue
        found = {}
        for row in payload.get("data") or []:
            try:
                found[int(row["cik"])] = float(row["val"])
            except (KeyError, TypeError, ValueError):
                continue
        if len(found) >= 1000:
            return found
    return {}


def load_submissions(cik: int) -> dict:
    cik10 = f"{int(cik):010d}"
    return sec_get(f"https://data.sec.gov/submissions/CIK{cik10}.json", f"sub_{cik10}.json")


def load_facts(cik: int) -> dict:
    cik10 = f"{int(cik):010d}"
    return sec_get(f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik10}.json", f"facts_{cik10}.json")


def _units(facts: dict, taxonomy: str, concept: str) -> dict:
    return (((facts.get("facts") or {}).get(taxonomy) or {}).get(concept) or {}).get("units") or {}


def _asof_rows(rows: list[dict], asof: str) -> list[dict]:
    chosen = {}
    for row in rows:
        filed = str(row.get("filed") or "")
        if not filed or filed > asof:
            continue
        if str(row.get("form") or "") not in ALLOWED_FORMS:
            continue
        key = (row.get("start") or "", row.get("end") or "", row.get("unit") or "")
        prev = chosen.get(key)
        if prev is None or filed > prev.get("filed", "") or (filed == prev.get("filed") and str(row.get("accn") or "") > str(prev.get("accn") or "")):
            chosen[key] = row
    return list(chosen.values())


CONTRACT_REVENUE_CONCEPTS = {
    "RevenueFromContractWithCustomerExcludingAssessedTax",
    "RevenueFromContractWithCustomerIncludingAssessedTax",
    "RevenueFromContractsWithCustomers",
}
TOTAL_REVENUE_CONCEPTS = {"Revenues", "SalesRevenueNet", "Revenue"}
# A contract-revenue tag can be only fees or other ASC 606 amounts. If a total
# revenue tag covers the same latest period and is at least twice as large, the
# contract tag is a subset and the total is the company revenue.
SUBSET_REVENUE_RATIO = 2.0


def concept_rows(facts: dict, concepts: tuple, asof: str) -> tuple[list[dict], str]:
    best_rows, best_unit, best_end = [], "", ""
    for taxonomy, concept in concepts:
        units = _units(facts, taxonomy, concept)
        if not units:
            continue
        unit = "USD" if "USD" in units else ("shares" if "shares" in units else next(iter(units)))
        rows = []
        for item in units.get(unit) or []:
            row = dict(item)
            row["unit"] = unit
            rows.append(row)
        kept = _asof_rows(rows, asof)
        if not kept:
            continue
        latest = max(str(row.get("end") or "") for row in kept)
        if latest > best_end:
            best_rows, best_unit, best_end = kept, unit, latest
    return best_rows, best_unit


def select_revenue_rows(facts: dict, asof: str) -> tuple[list[dict], str]:
    """Pick trailing revenue. Prefer a current total when the first tag is only a subset."""
    candidates = []
    for taxonomy, concept in REVENUE_CONCEPTS:
        rows, unit = concept_rows(facts, ((taxonomy, concept),), asof)
        if not rows:
            continue
        latest = max(str(row.get("end") or "") for row in rows)
        candidates.append((concept, rows, unit, latest))
    if not candidates:
        return [], ""
    newest = max(item[3] for item in candidates)
    current = [item for item in candidates if item[3] == newest]
    concept, rows, unit, _latest = current[0]
    chosen_ttm = ttm_from_rows(rows)
    if concept in CONTRACT_REVENUE_CONCEPTS and chosen_ttm and chosen_ttm.get("value"):
        best = None
        for total_concept, total_rows, total_unit, _end in current:
            if total_concept not in TOTAL_REVENUE_CONCEPTS:
                continue
            total_ttm = ttm_from_rows(total_rows)
            if not total_ttm or not total_ttm.get("value"):
                continue
            if revenue_series_inconsistent(total_rows):
                continue
            if total_ttm["value"] >= chosen_ttm["value"] * SUBSET_REVENUE_RATIO:
                if best is None or total_ttm["value"] > best[0]:
                    best = (total_ttm["value"], total_rows, total_unit)
        if best:
            return best[1], best[2]
    return rows, unit


def _days(start: str, end: str) -> int:
    return (date.fromisoformat(end) - date.fromisoformat(start)).days


def ttm_from_rows(rows: list[dict]) -> dict | None:
    duration = [r for r in rows if r.get("start") and r.get("end") and r.get("val") is not None]
    if not duration:
        return None
    duration.sort(key=lambda r: (r["end"], r.get("filed") or ""))
    latest_end = duration[-1]["end"]
    fy = [r for r in duration if r["end"] == latest_end and 350 <= _days(r["start"], r["end"]) <= 380]
    if fy:
        current = fy[-1]
        prior = _prior_year_fy(duration, current)
        return _ttm_result(current["val"], None if prior is None else prior["val"], current)
    ytd = [r for r in duration if r["end"] == latest_end and 80 <= _days(r["start"], r["end"]) < 350]
    if ytd:
        current = max(ytd, key=lambda r: _days(r["start"], r["end"]))
        prior_fy = _fy_before(duration, current["start"])
        prior_ytd = _same_span_year_ago(duration, current)
        if prior_fy and prior_ytd:
            value = current["val"] + prior_fy["val"] - prior_ytd["val"]
            prior_value = None
            older_fy = _fy_before(duration, prior_fy["start"])
            older_ytd = _same_span_year_ago(duration, prior_ytd)
            if older_fy and older_ytd:
                prior_value = prior_ytd["val"] + older_fy["val"] - older_ytd["val"]
            elif prior_fy:
                prior_value = prior_fy["val"]
            return {
                "value": value,
                "prior": prior_value,
                "end": current["end"],
                "filed": current.get("filed"),
                "form": current.get("form"),
                "start": prior_fy["end"],
            }
    quarters = [r for r in duration if 80 <= _days(r["start"], r["end"]) <= 100]
    quarters.sort(key=lambda r: r["end"])
    if len(quarters) >= 4:
        last4 = quarters[-4:]
        ends = [q["end"] for q in last4]
        if len(set(ends)) == 4:
            value = sum(q["val"] for q in last4)
            prior = sum(q["val"] for q in quarters[-8:-4]) if len(quarters) >= 8 else None
            return {"value": value, "prior": prior, "end": last4[-1]["end"], "filed": last4[-1].get("filed"), "form": last4[-1].get("form"), "start": last4[0]["start"]}
    annuals = [r for r in duration if 350 <= _days(r["start"], r["end"]) <= 380]
    if annuals:
        current = annuals[-1]
        prior = annuals[-2] if len(annuals) >= 2 else None
        return _ttm_result(current["val"], None if prior is None else prior["val"], current)
    return None


def _ttm_result(value, prior, row):
    return {"value": value, "prior": prior, "end": row["end"], "filed": row.get("filed"), "form": row.get("form"), "start": row.get("start")}


def _prior_year_fy(rows, current):
    target_end = date.fromisoformat(current["end"]) - timedelta(days=365)
    cands = [r for r in rows if 350 <= _days(r["start"], r["end"]) <= 380 and abs((date.fromisoformat(r["end"]) - target_end).days) <= 20]
    return cands[-1] if cands else None


def _fy_before(rows, start):
    start_d = date.fromisoformat(start)
    cands = [r for r in rows if 350 <= _days(r["start"], r["end"]) <= 380 and date.fromisoformat(r["end"]) < start_d]
    return cands[-1] if cands else None


def _same_span_year_ago(rows, current):
    end = date.fromisoformat(current["end"]) - timedelta(days=365)
    span = _days(current["start"], current["end"])
    cands = [
        r for r in rows
        if abs((date.fromisoformat(r["end"]) - end).days) <= 20 and abs(_days(r["start"], r["end"]) - span) <= 20
    ]
    return cands[-1] if cands else None


def instant_on_or_before(rows: list[dict], asof: str, target: str | None = None) -> dict | None:
    inst = [r for r in rows if r.get("end") and not r.get("start") and r["end"] <= asof]
    if target:
        inst = [r for r in inst if r["end"] <= target]
    if not inst:
        inst = [r for r in rows if r.get("end") and r["end"] <= (target or asof)]
    if not inst:
        return None
    inst.sort(key=lambda r: (r["end"], r.get("filed") or ""))
    return inst[-1]


def latest_debt(facts: dict, asof: str) -> tuple[float | None, str]:
    parts = []
    period = ""
    used = set()
    for taxonomy, concept in DEBT_CONCEPTS:
        rows, unit = concept_rows(facts, ((taxonomy, concept),), asof)
        if not rows or unit != "USD":
            continue
        point = instant_on_or_before(rows, asof)
        if not point:
            continue
        parts.append(float(point["val"]))
        period = point["end"]
        used.add(concept)
        if concept in {"LongTermDebt", "Borrowings", "LongTermDebtAndCapitalLeaseObligations"}:
            return float(point["val"]), period
    if not parts:
        return None, ""
    # Avoid double counting current + noncurrent when a total concept was absent.
    return sum(parts), period


def convert_to_usd(value: float, unit: str, end: str) -> float | None:
    if unit in {"USD", "usd"}:
        return value
    rate = treasury_rate(unit, end)
    if not rate:
        return None
    return value / rate


_FX = {}


def treasury_rate(unit: str, end: str) -> float | None:
    mapping = {"CAD": "Canada-Dollar", "TWD": "Taiwan-Dollar", "EUR": "Euro Zone-Euro", "GBP": "United Kingdom-Pound", "JPY": "Japan-Yen", "CNY": "China-Renminbi"}
    label = mapping.get(unit)
    if not label:
        return None
    key = (label, end[:7])
    if key in _FX:
        return _FX[key]
    url = (
        "https://api.fiscaldata.treasury.gov/services/api/fiscal_service/v1/accounting/od/rates_of_exchange"
        f"?filter=country_currency_desc:eq:{urllib.parse.quote(label)},record_date:lte:{end}&sort=-record_date&page[size]=1"
    )
    try:
        payload = fetch_json(url, timeout=20)
        rows = payload.get("data") or []
        rate = float(rows[0]["exchange_rate"]) if rows else None
    except (NETWORK_ERRORS, KeyError, ValueError, IndexError):
        rate = None
    _FX[key] = rate
    return rate


def fetch_prices(symbol: str, range_: str = "10y") -> dict:
    cache_name = f"px_{symbol.replace('/', '_')}_{range_}.json"
    cache_file = _cache_path(cache_name)
    if cache_file.exists() and time.time() - cache_file.stat().st_mtime < 20 * 3600:
        return json.loads(cache_file.read_text(encoding="utf-8"))
    path = urllib.parse.quote(symbol)
    last_error = None
    for host in ("query1", "query2"):
        url = f"https://{host}.finance.yahoo.com/v8/finance/chart/{path}?range={range_}&interval=1d&events=split"
        try:
            result = fetch_json(url, timeout=20)["chart"]["result"][0]
            break
        except NETWORK_ERRORS as exc:
            last_error = exc
            time.sleep(0.2)
    else:
        raise RuntimeError(f"{symbol}: {last_error}")
    quote = result["indicators"]["quote"][0]
    bars = []
    for i, stamp in enumerate(result.get("timestamp") or []):
        close = quote["close"][i]
        volume = quote["volume"][i]
        if close is None:
            continue
        day = datetime.utcfromtimestamp(stamp).date().isoformat()
        bars.append({"date": day, "close": float(close), "volume": float(volume or 0)})
    splits = []
    for item in ((result.get("events") or {}).get("splits") or {}).values():
        stamp = item.get("date")
        if not stamp:
            continue
        splits.append({
            "date": datetime.utcfromtimestamp(stamp).date().isoformat(),
            "numerator": float(item.get("numerator") or 0),
            "denominator": float(item.get("denominator") or 1) or 1,
        })
    splits.sort(key=lambda s: s["date"])
    payload = {"bars": bars, "splits": splits, "name": (result.get("meta") or {}).get("shortName") or symbol}
    cache_file.write_text(json.dumps(payload), encoding="utf-8")
    return payload


def split_factor_after(splits: list[dict], day: str) -> float:
    """Adjust only for splits after this date. Callers should pass the filing date when a later filing already restated the share count."""
    factor = 1.0
    for split in splits:
        if split["date"] > day and split["denominator"]:
            factor *= split["numerator"] / split["denominator"]
    return factor


def revenue_series_inconsistent(rows: list[dict]) -> bool:
    """True when a longer year-to-date figure is smaller than a shorter one in the same fiscal year."""
    by_start: dict[str, list[dict]] = {}
    for row in rows:
        if row.get("start") and row.get("end") and row.get("val") is not None:
            by_start.setdefault(row["start"], []).append(row)
    for group in by_start.values():
        group.sort(key=lambda r: r["end"])
        for earlier, later in zip(group, group[1:]):
            if float(later["val"]) + 1 < float(earlier["val"]) * 0.98:
                return True
    return False


def _investment_value(facts: dict, tag: str, asof: str, end: str):
    rows, unit = concept_rows(facts, (("us-gaap", tag),), asof)
    if unit and unit != "USD":
        return None
    matched = [row for row in rows if row.get("end") == end and not row.get("start") and row.get("val") is not None]
    if not matched:
        return None
    matched.sort(key=lambda row: row.get("filed") or "")
    return float(matched[-1]["val"])


def _had_earlier_investments(facts: dict, asof: str, end: str) -> bool:
    """Recent unmatched investment tags need a check. Tags older than about 15 months are treated as no longer held."""
    cutoff = (date.fromisoformat(end) - timedelta(days=456)).isoformat()
    for tag in INVESTMENT_TAGS:
        rows, _unit = concept_rows(facts, (("us-gaap", tag),), asof)
        if any(row.get("end") and cutoff <= row["end"] < end and not row.get("start") for row in rows):
            return True
    return False


def liquid_funds(facts: dict, asof: str, cash: float | None, cash_end: str | None) -> dict:
    """Cash plus marketable securities on the same balance-sheet date. Strategic stakes are excluded."""
    if cash is None or not cash_end:
        return {"value": cash, "needs_check": False, "short": None, "long": None}
    short = next((value for tag in SHORT_INVESTMENT_TAGS if (value := _investment_value(facts, tag, asof, cash_end)) is not None), None)
    long = next((value for tag in LONG_INVESTMENT_TAGS if (value := _investment_value(facts, tag, asof, cash_end)) is not None), None)
    total = next((value for tag in TOTAL_INVESTMENT_TAGS if (value := _investment_value(facts, tag, asof, cash_end)) is not None), None)
    if short is None and long is None and total is None:
        if _had_earlier_investments(facts, asof, cash_end):
            return {"value": None, "needs_check": True, "short": None, "long": None}
        return {"value": cash, "needs_check": False, "short": 0.0, "long": 0.0}
    if short is None and long is None:
        investments = total
    elif short is None and total is not None and long is not None and total >= long:
        investments = total
    elif long is None and total is not None and short is not None and total >= short:
        investments = total
    else:
        investments = (short or 0.0) + (long or 0.0)
    return {"value": cash + investments, "needs_check": False, "short": short, "long": long, "investments": investments}


def share_points(facts: dict, asof: str) -> list[dict]:
    """Latest restated outstanding shares, falling back to basic weighted shares."""
    outstanding = []
    for taxonomy, concept in (("dei", "EntityCommonStockSharesOutstanding"), ("us-gaap", "CommonStockSharesOutstanding")):
        rows, _unit = concept_rows(facts, ((taxonomy, concept),), asof)
        outstanding.extend(row for row in rows if row.get("end") and not row.get("start") and float(row.get("val") or 0) > 0)
    if outstanding:
        latest_end = max(row["end"] for row in outstanding)
        if latest_end >= (date.fromisoformat(asof) - timedelta(days=550)).isoformat():
            return outstanding
    rows, _unit = concept_rows(facts, (("us-gaap", "WeightedAverageNumberOfSharesOutstandingBasic"),), asof)
    return [row for row in rows if row.get("end") and float(row.get("val") or 0) > 0]


def price_stats(prices: dict, asof: str | None = None) -> dict:
    bars = [b for b in prices.get("bars") or [] if not asof or b["date"] <= asof]
    if not bars:
        return {}
    last = bars[-1]
    window = bars[-20:]
    dollars = [b["close"] * b["volume"] for b in window if b["volume"]]
    sma = None
    if len(bars) >= 200:
        sma = sum(b["close"] for b in bars[-200:]) / 200
    return {
        "price": last["close"],
        "price_date": last["date"],
        "dollar_volume": median(dollars) if dollars else 0.0,
        "sma200": sma,
        "bars": bars,
    }


def next_close(bars: list[dict], day: str) -> dict | None:
    for bar in bars:
        if bar["date"] > day:
            return bar
    return None


def close_on_or_after(bars: list[dict], day: str) -> dict | None:
    for bar in bars:
        if bar["date"] >= day:
            return bar
    return None


def build_metrics(ticker: str, cik: int, name: str, asof: str, prices: dict | None = None, facts: dict | None = None, submissions: dict | None = None) -> dict:
    submissions = submissions or load_submissions(cik)
    facts = facts or load_facts(cik)
    forms = ((submissions.get("filings") or {}).get("recent") or {}).get("form") or []
    foreign = any(form in {"20-F", "40-F", "6-K", "20-F/A", "40-F/A"} for form in forms[:40])
    sic = submissions.get("sic")
    sources = [
        {"label": "SEC 公司申報摘要", "url": f"https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&CIK={cik:010d}&owner=exclude&count=10"},
        {"label": "SEC XBRL 事實", "url": f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json"},
    ]
    metrics = {
        "ticker": ticker,
        "name": submissions.get("name") or name,
        "cik": cik,
        "sic": sic,
        "foreign": foreign,
        "sources": sources,
        "currency": "USD",
    }
    revenue_rows, rev_unit = select_revenue_rows(facts, asof)
    income_rows, inc_unit = concept_rows(facts, INCOME_CONCEPTS, asof)
    ocf_rows, ocf_unit = concept_rows(facts, OCF_CONCEPTS, asof)
    capex_rows, capex_unit = concept_rows(facts, CAPEX_CONCEPTS, asof)
    cash_rows, cash_unit = concept_rows(facts, CASH_CONCEPTS, asof)
    share_rows = share_points(facts, asof)

    revenue = ttm_from_rows(revenue_rows)
    revenue_check = revenue_series_inconsistent(revenue_rows)
    if not revenue:
        metrics["insufficient"] = True
        metrics["insufficient_reason"] = "沒有可用的近十二個月營收。外國發行人或 XBRL 過舊時會這樣，不能用猜測補上。"
        return metrics
    if date.fromisoformat(asof) - date.fromisoformat(revenue["end"]) > timedelta(days=550):
        metrics["insufficient"] = True
        metrics["insufficient_reason"] = f"最近營收期間停在 {revenue['end']}，資料過舊，標成資料不足。"
        metrics["period"] = revenue["end"]
        metrics["filed"] = revenue.get("filed")
        return metrics

    def usd_amount(block, unit):
        if not block:
            return None
        value = convert_to_usd(float(block["value"]), unit, block["end"])
        prior = None if block.get("prior") is None else convert_to_usd(float(block["prior"]), unit, block["end"])
        if value is None:
            return None
        return {"value": value, "prior": prior, "end": block["end"], "filed": block.get("filed")}

    revenue_usd = usd_amount(revenue, rev_unit)
    income = usd_amount(ttm_from_rows(income_rows), inc_unit)
    ocf = usd_amount(ttm_from_rows(ocf_rows), ocf_unit)
    capex = usd_amount(ttm_from_rows(capex_rows), capex_unit)
    if revenue_usd is None:
        metrics["insufficient"] = True
        metrics["insufficient_reason"] = f"營收幣別是 {rev_unit}，沒有官方匯率可換算。"
        return metrics

    cash_point = instant_on_or_before(cash_rows, asof)
    cash = None
    if cash_point:
        cash = convert_to_usd(float(cash_point["val"]), cash_unit, cash_point["end"])
    funds = liquid_funds(facts, asof, cash, None if not cash_point else cash_point.get("end"))
    debt, debt_period = latest_debt(facts, asof)

    splits = (prices or {}).get("splits") or []
    shares_now = instant_on_or_before(share_rows, asof)
    shares_1y = instant_on_or_before(share_rows, asof, (date.fromisoformat(asof) - timedelta(days=365)).isoformat())
    shares_3y = instant_on_or_before(share_rows, asof, (date.fromisoformat(asof) - timedelta(days=365 * 3)).isoformat())

    def adj(point):
        if not point:
            return None
        # A later filing that restates an old period is usually already split-adjusted.
        basis = point.get("filed") or point["end"]
        return float(point["val"]) * split_factor_after(splits, basis)

    now_shares = adj(shares_now)
    old_1y = adj(shares_1y)
    old_3y = adj(shares_3y)
    dilution_1y = None if not now_shares or not old_1y else now_shares / old_1y - 1
    dilution_3y = None if not now_shares or not old_3y else now_shares / old_3y - 1
    share_check = False
    if dilution_1y is not None and (dilution_1y <= -0.20 or dilution_1y >= 0.50):
        share_check = True
        dilution_1y = None
    if dilution_3y is not None and (dilution_3y <= -0.30 or dilution_3y >= 0.80):
        share_check = True
        dilution_3y = None

    stats = price_stats(prices or {}, asof) if prices else {}
    price = stats.get("price")
    market_cap = None if price is None or not now_shares else price * now_shares
    ps = None if not market_cap or not revenue_usd["value"] else market_cap / revenue_usd["value"]
    fcf = None
    if ocf and capex:
        fcf = ocf["value"] - abs(capex["value"])
    elif ocf and not capex_rows:
        fcf = None

    metrics.update({
        "period": revenue_usd["end"],
        "filed": revenue_usd.get("filed") or revenue.get("filed"),
        "revenue_ttm": None if revenue_check else revenue_usd["value"],
        "revenue_yoy": None if revenue_check or not revenue_usd.get("prior") else revenue_usd["value"] / revenue_usd["prior"] - 1,
        "revenue_needs_check": revenue_check,
        "net_income_ttm": None if not income else income["value"],
        "net_income_prior": None if not income else income.get("prior"),
        "ocf_ttm": None if not ocf else ocf["value"],
        "fcf_ttm": fcf,
        "cash": cash,
        "liquid_funds": funds.get("value"),
        "liquid_needs_check": funds.get("needs_check"),
        "short_investments": funds.get("short"),
        "long_investments": funds.get("long"),
        "cash_date": None if not cash_point else cash_point.get("end"),
        "debt": debt,
        "debt_period": debt_period,
        "shares": now_shares,
        "dilution_1y": dilution_1y,
        "dilution_3y": dilution_3y,
        "share_needs_check": share_check,
        "price": price,
        "price_date": stats.get("price_date"),
        "sma200": stats.get("sma200"),
        "dollar_volume": stats.get("dollar_volume"),
        "ps": ps,
        "currency": "USD" if rev_unit == "USD" else rev_unit,
    })
    if foreign and (metrics["ocf_ttm"] is None or metrics["cash"] is None):
        # Keep computed fields, but classification will mark missing checks as 資料不足.
        metrics["foreign_gap"] = True
    return metrics
