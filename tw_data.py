"""Official TWSE / TPEx data loaders."""

from __future__ import annotations

import csv
import io
import json
import re
import threading
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from pathlib import Path
from statistics import pstdev

from common import NETWORK_ERRORS, TW_TZ, USER_AGENT, fetch_json, parse_number

SESSION_CACHE = Path(__file__).resolve().parent / ".cache" / "tw_sessions"
COMPANY_CACHE = Path(__file__).resolve().parent / ".cache" / "tw_companies.json"
SEED_DIR = Path(__file__).resolve().parent / "seed"
SEED_COMPANIES = SEED_DIR / "tw_companies.json"
SEED_SESSIONS = SEED_DIR / "tw_sessions"
SEED_INDEX_CLOSES = SEED_DIR / "tw_index_closes.json"
LISTED_MIN_UNIVERSE = 800
OTC_MIN_UNIVERSE = 400
COMPANY_TTL = 6 * 3600
_COMPANY_MEM: tuple[float, dict, list[str]] | None = None
_COMPANY_LOCK = threading.Lock()

COMMON_CODE = re.compile(r"^[1-9]\d{3}$")
MIS_URL = "https://mis.twse.com.tw/stock/api/getStockInfo.jsp?json=1&delay=0&ex_ch="
MIS_REFERER = "https://mis.twse.com.tw/stock/index.jsp"
# Community measurements put the public MIS page near 3 requests / 5 seconds and
# about 120 symbols per call. Stay inside those limits: smaller batches, one
# request at a time, and a gap between calls. Do not rotate identities.
MIS_BATCH = 50
MIS_TIMEOUT = 18
MIS_GAP = 1.7
MIS_RETRIES = 3
MIS_WORKERS = 1
COVERAGE_MIN_RATIO = 0.80
COVERAGE_FULL_RATIO = 0.95
COVERAGE_MIN_LISTED = 0.75
_MIS_GAP_NOW = MIS_GAP
_MIS_LOCK = threading.Lock()
_MIS_LAST = 0.0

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
    payload = _retry_call(lambda: fetch_json(url))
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
    payload = fetch_json("https://www.tpex.org.tw/openapi/v1/tpex_mainboard_daily_close_quotes", timeout=40)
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


_INST_LOCK = threading.Lock()
_INST_KEEP: dict[str, dict] = {}
_INST_VERSION = 0
_INST_RETRYING: set[str] = set()
_INST_RETRY = {"delay": 30.0, "next_at": 0.0, "day": ""}
_INST_HOOK = None


def set_institution_hook(hook) -> None:
    global _INST_HOOK
    _INST_HOOK = hook


INST_REVISE_SECONDS = 20 * 60


def _snapshot_from_kept(kept: dict) -> dict:
    listed = dict(kept.get("listed") or {})
    otc = dict(kept.get("otc") or {})
    flows = {}
    flows.update(listed)
    flows.update(otc)
    return {
        "flows": flows,
        "listed": listed,
        "otc": otc,
        "listed_ok": bool(listed),
        "otc_ok": bool(otc),
        "listed_date": kept.get("listed_date") or "",
        "otc_date": kept.get("otc_date") or "",
        "complete": bool(listed and otc),
        "listed_count": len(listed),
        "otc_count": len(otc),
        "version": int(kept.get("version") or 0),
        "listed_read_at": kept.get("listed_read_at") or "",
        "otc_read_at": kept.get("otc_read_at") or "",
        "read_at": max(kept.get("listed_read_at") or "", kept.get("otc_read_at") or ""),
    }


def institution_snapshot(day_iso: str) -> dict:
    """Flows and per-market status from one locked read."""
    with _INST_LOCK:
        return _snapshot_from_kept(_INST_KEEP.get(day_iso) or {})


def institution_notes(snapshot: dict) -> list[str]:
    notes = []
    if snapshot.get("complete"):
        return notes
    missing = []
    if not snapshot.get("listed_ok"):
        missing.append("上市")
    if not snapshot.get("otc_ok"):
        missing.append("上櫃")
    if missing:
        notes.append("法人資料不完整，缺" + "、".join(missing) + "。缺的市場不當成零，族群法人合計先不顯示。")
    return notes


def kept_institutions(day_iso: str) -> dict[str, dict]:
    return dict(institution_snapshot(day_iso)["flows"])


def institution_status(day_iso: str) -> dict:
    snapshot = institution_snapshot(day_iso)
    return {
        "listed_ok": snapshot["listed_ok"],
        "otc_ok": snapshot["otc_ok"],
        "listed_date": snapshot["listed_date"],
        "otc_date": snapshot["otc_date"],
        "complete": snapshot["complete"],
        "listed_count": snapshot["listed_count"],
        "otc_count": snapshot["otc_count"],
        "version": snapshot["version"],
        "read_at": snapshot.get("read_at") or "",
    }


def _remember_institutions(day_iso: str, market: str, inst_date: str, flows: dict) -> None:
    if inst_date != day_iso or not flows:
        return False
    global _INST_VERSION
    with _INST_LOCK:
        slot = _INST_KEEP.setdefault(day_iso, {})
        previous = slot.get(market) or {}
        if previous and len(flows) < len(previous):
            return False
        changed = previous != flows
        slot[market] = dict(flows)
        slot[f"{market}_date"] = inst_date
        slot[f"{market}_read_at"] = datetime.now(TW_TZ).strftime("%Y-%m-%d %H:%M:%S")
        if changed or not previous:
            _INST_VERSION += 1
            slot["version"] = _INST_VERSION
        return changed or not previous


def _fetch_institution_market(day_iso: str, market: str) -> tuple[dict, str]:
    day = date.fromisoformat(day_iso)
    label = "上市" if market == "listed" else "上櫃"
    loader = load_listed_institutions if market == "listed" else load_otc_institutions
    try:
        inst_date, flows = loader(day)
    except NETWORK_ERRORS as exc:
        return {}, f"{label}法人資料暫時讀不到（{exc}）"
    if inst_date != day_iso or not flows:
        return {}, f"{label}法人資料尚未公布"
    kept = institution_snapshot(day_iso)
    previous = kept["listed"] if market == "listed" else kept["otc"]
    accepted = _remember_institutions(day_iso, market, inst_date, flows)
    if previous and not accepted and len(flows) < len(previous):
        return previous, ""
    return flows, ""


def institutions_revision_due(day_iso: str) -> bool:
    if not day_iso or day_iso != datetime.now(TW_TZ).date().isoformat():
        return False
    now = datetime.now(TW_TZ)
    if now.hour < 16 or now.hour >= 23:
        return False
    snapshot = institution_snapshot(day_iso)
    if not snapshot.get("complete"):
        return False
    stamp = snapshot.get("read_at") or ""
    if not stamp:
        return True
    try:
        read_at = datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S").replace(tzinfo=TW_TZ)
    except ValueError:
        return True
    return (now - read_at).total_seconds() >= INST_REVISE_SECONDS


def refresh_revised_institutions(day_iso: str) -> bool:
    """Re-read both markets. Keep the previous copy if the new one is empty or shorter."""
    if not day_iso:
        return False
    changed = False
    for market in ("listed", "otc"):
        before = institution_snapshot(day_iso)
        kept_count = before["listed_count"] if market == "listed" else before["otc_count"]
        flows, _note = _fetch_institution_market(day_iso, market)
        after = institution_snapshot(day_iso)
        new_count = after["listed_count"] if market == "listed" else after["otc_count"]
        if flows and new_count >= kept_count and after.get("version") != before.get("version"):
            changed = True
    return changed


def retry_missing_institutions(day_iso: str) -> None:
    if not day_iso:
        return
    status = institution_status(day_iso)
    missing = [market for market, ok in (("listed", status["listed_ok"]), ("otc", status["otc_ok"])) if not ok]
    if not missing:
        with _INST_LOCK:
            _INST_RETRY["delay"] = 30.0
            _INST_RETRY["next_at"] = 0.0
        return
    now = time.time()
    with _INST_LOCK:
        if day_iso in _INST_RETRYING:
            return
        if _INST_RETRY.get("day") == day_iso and now < float(_INST_RETRY.get("next_at") or 0):
            return
        delay = float(_INST_RETRY.get("delay") or 30.0)
        if _INST_RETRY.get("day") != day_iso:
            delay = 30.0
        _INST_RETRYING.add(day_iso)
        _INST_RETRY["day"] = day_iso
        _INST_RETRY["next_at"] = now + delay
        _INST_RETRY["delay"] = min(delay * 2, 180.0)

    def _run():
        improved = False
        try:
            before = institution_status(day_iso)
            for market in missing:
                flows, _note = _fetch_institution_market(day_iso, market)
                if flows:
                    improved = True
            after = institution_status(day_iso)
            if after.get("complete"):
                with _INST_LOCK:
                    _INST_RETRY["delay"] = 30.0
                    _INST_RETRY["next_at"] = 0.0
            elif improved or after.get("listed_ok") != before.get("listed_ok") or after.get("otc_ok") != before.get("otc_ok"):
                improved = True
        finally:
            with _INST_LOCK:
                _INST_RETRYING.discard(day_iso)
        if improved and _INST_HOOK:
            try:
                _INST_HOOK(day_iso)
            except Exception as exc:
                print(f"[tw] institution rebuild failed: {exc}")

    threading.Thread(target=_run, daemon=True).start()


def load_institutions(day_iso: str) -> tuple[dict[str, dict], list[str]]:
    """Listed and OTC institutional flows for one day. Validated markets are kept."""
    snapshot = institution_snapshot(day_iso)
    notes = []
    for market, ok in (("listed", snapshot["listed_ok"]), ("otc", snapshot["otc_ok"])):
        if ok:
            continue
        flows, note = _fetch_institution_market(day_iso, market)
        if not flows and note:
            notes.append(note)
    snapshot = institution_snapshot(day_iso)
    if not snapshot["complete"]:
        retry_missing_institutions(day_iso)
        notes = institution_notes(snapshot) or notes
    else:
        notes = []
    return dict(snapshot["flows"]), notes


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


def fetch_text(url: str, timeout: float = 30) -> str:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read().decode("utf-8-sig", "replace")


def _retry_call(fn, attempts: int = 3, delay: float = 1.2):
    last = None
    for attempt in range(attempts):
        try:
            return fn()
        except NETWORK_ERRORS as exc:
            last = exc
            print(f"[companies] attempt {attempt + 1}/{attempts} failed: {exc}")
            if attempt + 1 < attempts:
                time.sleep(delay * (attempt + 1))
    raise last


def universe_counts(companies: dict[str, dict]) -> tuple[int, int]:
    listed = sum(1 for info in companies.values() if info.get("ex") == "tse")
    otc = sum(1 for info in companies.values() if info.get("ex") == "otc")
    return listed, otc


def universe_complete(companies: dict[str, dict]) -> bool:
    listed, otc = universe_counts(companies)
    return listed >= LISTED_MIN_UNIVERSE and otc >= OTC_MIN_UNIVERSE


def _parse_listed_companies(rows) -> dict[str, dict]:
    found = {}
    for item in rows or []:
        code = str(item.get("公司代號", "")).strip()
        if COMMON_CODE.match(code):
            found[code] = {
                "name": str(item.get("公司簡稱", "")).strip() or code,
                "industry": industry_name(item.get("產業別")),
                "ex": "tse",
                "market": "上市",
            }
    return found


def _parse_otc_companies(rows) -> tuple[dict[str, dict], str]:
    found = {}
    as_of = ""
    for item in rows or []:
        code = str(item.get("SecuritiesCompanyCode", "")).strip()
        if COMMON_CODE.match(code):
            found[code] = {
                "name": str(item.get("CompanyAbbreviation", "")).strip() or code,
                "industry": industry_name(item.get("SecuritiesIndustryCode")),
                "ex": "otc",
                "market": "上櫃",
            }
            stamp = str(item.get("Date") or "")
            if stamp:
                as_of = roc_to_iso(stamp) if stamp[:3].isdigit() and len(stamp) >= 7 else stamp
    return found, as_of


def _parse_otc_csv(text: str) -> tuple[dict[str, dict], str]:
    found = {}
    as_of = ""
    for item in csv.DictReader(io.StringIO(text)):
        code = str(item.get("公司代號", "")).strip()
        if COMMON_CODE.match(code):
            found[code] = {
                "name": str(item.get("公司簡稱", "")).strip() or code,
                "industry": industry_name(item.get("產業別")),
                "ex": "otc",
                "market": "上櫃",
            }
            stamp = str(item.get("出表日期") or "")
            if stamp:
                as_of = roc_to_iso(stamp)
    return found, as_of


def _read_company_file(path: Path) -> dict | None:
    if not path.exists():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    companies = payload.get("companies") or {}
    if universe_complete(companies):
        return payload
    return None


def _read_company_disk() -> dict | None:
    return _read_company_file(COMPANY_CACHE) or _read_company_file(SEED_COMPANIES)


def _write_company_disk(companies: dict[str, dict], listed_date: str, otc_date: str) -> None:
    if not universe_complete(companies):
        return
    COMPANY_CACHE.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "saved_at": datetime.now(TW_TZ).strftime("%Y-%m-%d %H:%M:%S"),
        "listed_date": listed_date,
        "otc_date": otc_date,
        "companies": companies,
    }
    try:
        COMPANY_CACHE.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass


def load_companies() -> tuple[dict[str, dict], list[str]]:
    """Common stock code -> name, industry and exchange channel."""
    found: dict[str, dict] = {}
    notes = []
    listed_date = ""
    otc_date = ""
    try:
        rows = _retry_call(lambda: fetch_json("https://openapi.twse.com.tw/v1/opendata/t187ap03_L"))
        found.update(_parse_listed_companies(rows))
        listed_date = datetime.now(TW_TZ).date().isoformat()
    except NETWORK_ERRORS as exc:
        notes.append(f"上市公司產業別讀不到（{exc}）")
    otc_found: dict[str, dict] = {}
    try:
        rows = _retry_call(lambda: fetch_json("https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap03_O", timeout=25))
        otc_found, otc_date = _parse_otc_companies(rows)
    except NETWORK_ERRORS as exc:
        notes.append(f"上櫃公司產業別主來源讀不到（{exc}）")
    if len(otc_found) < OTC_MIN_UNIVERSE:
        try:
            text = _retry_call(lambda: fetch_text("https://mopsfin.twse.com.tw/opendata/t187ap03_O.csv", timeout=30))
            otc_found, otc_date = _parse_otc_csv(text)
            if len(otc_found) >= OTC_MIN_UNIVERSE:
                notes.append(f"上櫃公司名單改用公開資訊觀測站 CSV，資料日 {otc_date or '未標示'}。")
        except NETWORK_ERRORS as exc:
            notes.append(f"上櫃公司名單備援 CSV 也讀不到（{exc}）")
    disk = _read_company_disk()
    if len(found) < LISTED_MIN_UNIVERSE and disk:
        for code, info in (disk.get("companies") or {}).items():
            if info.get("ex") == "tse" and code not in found:
                found[code] = info
        listed_date = disk.get("listed_date") or disk.get("saved_at") or ""
        notes.append(f"上市名單改用上次完整資料，日期 {listed_date or '未標示'}。")
    if len(otc_found) < OTC_MIN_UNIVERSE and disk:
        for code, info in (disk.get("companies") or {}).items():
            if info.get("ex") == "otc" and code not in found and code not in otc_found:
                otc_found[code] = info
        otc_date = disk.get("otc_date") or disk.get("saved_at") or ""
        notes.append(f"上櫃名單改用上次完整資料，日期 {otc_date or '未標示'}。")
    for code, info in otc_found.items():
        if code not in found:
            found[code] = info
    listed_n, otc_n = universe_counts(found)
    if listed_n < LISTED_MIN_UNIVERSE:
        notes.append(f"上市名單不足，目前只有 {listed_n} 檔，不能當成完整上市市場。")
    if otc_n < OTC_MIN_UNIVERSE:
        notes.append(f"缺上櫃資料，目前只有 {otc_n} 檔，族群排行暫不可用。")
    if not found:
        raise RuntimeError("讀不到公司產業別。" + " ".join(notes))
    if universe_complete(found):
        _write_company_disk(found, listed_date, otc_date)
    return found, notes


def get_companies(allow_seed: bool = True) -> tuple[dict[str, dict], list[str]]:
    """Return a company universe. Incomplete lists are not kept for the long TTL."""
    global _COMPANY_MEM
    now = time.time()
    with _COMPANY_LOCK:
        if _COMPANY_MEM and now - _COMPANY_MEM[0] < COMPANY_TTL and universe_complete(_COMPANY_MEM[1]):
            return _COMPANY_MEM[1], list(_COMPANY_MEM[2])
    if allow_seed:
        seed = _read_company_file(COMPANY_CACHE) or _read_company_file(SEED_COMPANIES)
        if seed:
            notes = [
                "公司名單先用已保存的公開資料，"
                f"日期 {seed.get('saved_at') or seed.get('listed_date') or '未標示'}。"
                "背景會再向證交所與櫃買更新。"
            ]
            companies = seed["companies"]
            with _COMPANY_LOCK:
                _COMPANY_MEM = (time.time(), companies, list(notes))
            return companies, notes
    companies, notes = load_companies()
    if universe_complete(companies):
        with _COMPANY_LOCK:
            _COMPANY_MEM = (time.time(), companies, list(notes))
    return companies, notes


def _refresh_companies_background() -> None:
    global _COMPANY_MEM
    try:
        companies, notes = load_companies()
        if universe_complete(companies):
            with _COMPANY_LOCK:
                _COMPANY_MEM = (time.time(), companies, list(notes))
    except Exception as exc:
        print(f"[companies] background refresh failed: {exc}")


def _mis_price(item: dict) -> float:
    """Last trade only. A bid, ask, or yesterday close is not a trade price."""
    return parse_number(item.get("z"))


def _pace_mis(sleeper=time.sleep) -> None:
    """Keep MIS calls under the public page's observed request rate."""
    global _MIS_LAST
    with _MIS_LOCK:
        wait = _MIS_GAP_NOW - (time.time() - _MIS_LAST)
        if wait > 0:
            sleeper(wait)
        _MIS_LAST = time.time()


def fetch_mis_payload(channels: list[str] | str, timeout: float = MIS_TIMEOUT, sleeper=time.sleep) -> dict:
    """Fetch one MIS snapshot. Empty bodies and non-OK codes count as failures."""
    if isinstance(channels, str):
        query = channels
        size = 1
    else:
        query = "|".join(channels)
        size = len(channels)
    _pace_mis(sleeper)
    request = urllib.request.Request(
        MIS_URL + query,
        headers={"User-Agent": USER_AGENT, "Referer": MIS_REFERER},
    )
    global _MIS_GAP_NOW
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read()
            status = getattr(response, "status", 200)
    except Exception:
        _MIS_GAP_NOW = min(_MIS_GAP_NOW * 1.4, 6.0)
        raise
    _MIS_GAP_NOW = max(MIS_GAP, _MIS_GAP_NOW * 0.92)
    text = raw.decode("utf-8", "replace").strip()
    if not text:
        _MIS_GAP_NOW = min(_MIS_GAP_NOW * 1.4, 6.0)
        raise RuntimeError(f"empty body status={status} bytes={len(raw)} size={size}")
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"invalid json status={status} bytes={len(raw)} size={size}") from exc
    if not isinstance(payload, dict):
        raise RuntimeError(f"unexpected payload status={status} size={size}")
    rtcode = str(payload.get("rtcode") or "")
    if rtcode and rtcode != "0000":
        raise RuntimeError(f"rtcode={rtcode} message={payload.get('rtmessage') or ''} size={size}")
    if not payload.get("msgArray"):
        raise RuntimeError(f"empty msgArray status={status} bytes={len(raw)} size={size}")
    return payload


def _quote_from_mis(item: dict, companies: dict[str, dict] | None = None) -> tuple[str, dict] | None:
    code = str(item.get("c", "")).strip()
    if companies is not None and code not in companies:
        return None
    prev = parse_number(item.get("y"))
    price = _mis_price(item)
    if not code or price <= 0 or prev <= 0:
        return None
    high = parse_number(item.get("h")) or price
    low = parse_number(item.get("l")) or price
    open_price = parse_number(item.get("o"))
    quote = {
        "price": price,
        "prev": prev,
        "open": open_price if open_price > 0 else None,
        "high": max(high, price),
        "low": min(low, price) if low > 0 else price,
        "value": parse_number(item.get("v")) * 1000 * price,
        "name": str(item.get("n") or "").strip(),
        "ex": str(item.get("ex") or "").strip(),
        "source": "mis",
    }
    return code, quote


def coverage_report(companies: dict[str, dict], quotes: dict[str, dict], failed_batches: int, batch_count: int) -> dict:
    listed_req = sum(1 for info in companies.values() if info.get("ex") == "tse")
    otc_req = sum(1 for info in companies.values() if info.get("ex") == "otc")
    listed_got = sum(1 for code in quotes if companies.get(code, {}).get("ex") == "tse")
    otc_got = sum(1 for code in quotes if companies.get(code, {}).get("ex") == "otc")
    requested = len(companies)
    received = len(quotes)
    ratio = (received / requested) if requested else 0.0
    listed_missing = listed_req < LISTED_MIN_UNIVERSE
    otc_missing = otc_req < OTC_MIN_UNIVERSE
    listed_ratio = (listed_got / listed_req) if listed_req else 0.0
    otc_ratio = (otc_got / otc_req) if otc_req else 0.0
    trustworthy = (
        requested > 0
        and not listed_missing
        and not otc_missing
        and ratio >= COVERAGE_MIN_RATIO
        and listed_ratio >= COVERAGE_MIN_LISTED
        and otc_ratio >= 0.75
    )
    provisional = bool(trustworthy and ratio < COVERAGE_FULL_RATIO)
    return {
        "requested": requested,
        "received": received,
        "listed_requested": listed_req,
        "listed_received": listed_got,
        "otc_requested": otc_req,
        "otc_received": otc_got,
        "ratio": round(ratio, 4),
        "listed_ratio": round(listed_ratio, 4),
        "otc_ratio": round(otc_ratio, 4),
        "listed_missing": listed_missing,
        "otc_missing": otc_missing,
        "listed_status": "missing" if listed_missing else "ok",
        "otc_status": "missing" if otc_missing else "ok",
        "failed_batches": failed_batches,
        "batch_count": batch_count,
        "trustworthy": bool(trustworthy),
        "provisional": provisional,
        "full_ratio": COVERAGE_FULL_RATIO,
        "min_ratio": COVERAGE_MIN_RATIO,
    }


def load_live_quotes(
    companies: dict[str, dict],
    fetch_batch=None,
    sleeper=time.sleep,
) -> tuple[dict[str, dict], str, str, list[str], dict]:
    """TWSE MIS snapshot (about 20 seconds delayed) for every company given."""
    channels = [f"{info['ex']}_{code}.tw" for code, info in companies.items()]
    batches = [channels[start : start + MIS_BATCH] for start in range(0, len(channels), MIS_BATCH)]
    injected_fetch = fetch_batch is not None
    fetch_batch = fetch_batch or (lambda batch: fetch_mis_payload(batch, sleeper=sleeper))

    quotes: dict[str, dict] = {}
    stamp = ("", "")
    pending = list(enumerate(batches, start=1))
    failed_batches = 0
    retried = 0
    ingest_lock = threading.Lock()

    def _ingest(payload: dict) -> int:
        nonlocal stamp
        added = 0
        for item in payload.get("msgArray") or []:
            parsed = _quote_from_mis(item, companies)
            if not parsed:
                continue
            code, quote = parsed
            quotes[code] = quote
            stamp = max(stamp, (str(item.get("d") or ""), str(item.get("t") or "")))
            added += 1
        return added

    def _fetch_one(index_batch):
        index, batch = index_batch
        payload = fetch_batch(batch)
        if not payload or not payload.get("msgArray"):
            raise RuntimeError("empty payload")
        return index, batch, payload

    # Tests inject fetch_batch; keep those runs single-threaded and deterministic.
    workers = 1 if injected_fetch else MIS_WORKERS
    for attempt in range(1, MIS_RETRIES + 1):
        next_pending = []
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {pool.submit(_fetch_one, item): item for item in pending}
            for future, item in futures.items():
                index, batch = item
                try:
                    _index, _batch, payload = future.result()
                    with ingest_lock:
                        _ingest(payload)
                except NETWORK_ERRORS as exc:
                    if attempt > 1:
                        retried += 1
                    print(
                        f"[mis] batch {index}/{len(batches)} attempt {attempt}/{MIS_RETRIES} "
                        f"failed size={len(batch)} first={batch[0]} last={batch[-1]} reason={exc}"
                    )
                    next_pending.append((index, batch))
        pending = next_pending
        if not pending:
            break
        if attempt < MIS_RETRIES:
            retried += len(pending)
            print(f"[mis] retrying {len(pending)} failed batches after attempt {attempt}")
            sleeper(2)
    no_last_trade = [code for code in companies if code not in quotes]
    missing = [f"{info['ex']}_{code}.tw" for code, info in companies.items() if code not in quotes]
    if missing:
        print(f"[mis] retrying {len(missing)} missing symbols")
        sleeper(2)
        for start in range(0, len(missing), MIS_BATCH):
            batch = missing[start : start + MIS_BATCH]
            try:
                payload = fetch_batch(batch)
                if payload and payload.get("msgArray"):
                    with ingest_lock:
                        _ingest(payload)
                    retried += 1
            except NETWORK_ERRORS as exc:
                print(f"[mis] missing-symbol batch failed size={len(batch)} first={batch[0]} reason={exc}")
    failed_batches = sum(
        1
        for batch in batches
        if not any(channel.split("_", 1)[1].split(".", 1)[0] in quotes for channel in batch)
    )
    coverage = coverage_report(companies, quotes, failed_batches, len(batches))
    print(
        "[mis] coverage "
        f"{coverage['received']}/{coverage['requested']} "
        f"listed {coverage['listed_received']}/{coverage['listed_requested']} "
        f"otc {coverage['otc_received']}/{coverage['otc_requested']} "
        f"failed_batches={failed_batches}/{len(batches)} "
        f"trustworthy={coverage['trustworthy']}"
    )
    if not quotes:
        raise RuntimeError("證交所即時行情讀不到")
    notes = []
    if failed_batches:
        notes.append(f"有 {failed_batches} 批即時行情沒讀到，名單可能少一些股票")
    if coverage.get("otc_missing"):
        notes.append("缺上櫃資料，族群排行暫不可用")
    elif coverage.get("listed_missing"):
        notes.append("缺上市資料，族群排行暫不可用")
    elif not coverage["trustworthy"]:
        notes.append(
            "即時行情覆蓋不足："
            f"讀到 {coverage['received']} / {coverage['requested']} 檔"
            f"（上市 {coverage['listed_received']} / {coverage['listed_requested']}，"
            f"上櫃 {coverage['otc_received']} / {coverage['otc_requested']}）。"
            "全市場成交、漲跌家數和族群排名目前不可信。"
        )
    coverage["retried"] = retried
    coverage["no_last_trade"] = sum(1 for code in companies if code not in quotes)
    if coverage["no_last_trade"]:
        notes.append(f"有 {coverage['no_last_trade']} 檔沒有最後成交價，沒有算進漲跌家數、漲跌和買賣壓。")
    return quotes, compact_to_iso(stamp[0]), stamp[1], notes, coverage


def close_coverage(quotes: dict[str, dict], companies: dict[str, dict] | None = None) -> dict:
    universe = companies or {}
    if universe:
        coverage = coverage_report(universe, quotes, failed_batches=0, batch_count=0)
    else:
        listed_got = len(quotes)
        coverage = {
            "requested": listed_got,
            "received": listed_got,
            "listed_requested": listed_got,
            "listed_received": listed_got,
            "otc_requested": 0,
            "otc_received": 0,
            "ratio": 0.0,
            "listed_ratio": 0.0,
            "otc_ratio": 0.0,
            "listed_missing": True,
            "otc_missing": True,
            "listed_status": "unknown",
            "otc_status": "unknown",
            "failed_batches": 0,
            "batch_count": 0,
            "trustworthy": False,
            "min_ratio": COVERAGE_MIN_RATIO,
        }
    coverage["source"] = "close"
    return coverage


def load_close_quotes(companies: dict[str, dict] | None = None) -> tuple[dict[str, dict], str, str, list[str], dict]:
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
    coverage = close_coverage(quotes, companies)
    if coverage.get("otc_missing"):
        notes.append("缺上櫃資料，族群排行暫不可用")
    elif coverage.get("listed_missing"):
        notes.append("缺上市資料，族群排行暫不可用")
    return quotes, quote_date, "收盤", notes, coverage


def _quote_from_close(close: float, change_pct: float, value: float, high: float | None = None, low: float | None = None, open_price: float | None = None) -> dict:
    prev = close / (1 + change_pct / 100) if change_pct != -100 else close
    return {
        "price": close,
        "prev": prev if prev > 0 else close,
        "open": open_price if open_price and open_price > 0 else None,
        "high": high or close,
        "low": low or close,
        "value": value,
        "source": "official_close",
    }


_OTC_OFFICIAL_LOCK = threading.Lock()
_OTC_OFFICIAL_RUNNING = False


def start_official_otc_fetch(day: date, companies: dict[str, dict], on_ready=None) -> None:
    """Fetch the official TPEx close without blocking the board."""
    global _OTC_OFFICIAL_RUNNING
    kept = kept_official_close(day.isoformat())
    if kept["otc"] and kept.get("otc_source") == "official_close":
        return
    with _OTC_OFFICIAL_LOCK:
        if _OTC_OFFICIAL_RUNNING:
            return
        _OTC_OFFICIAL_RUNNING = True

    def _run():
        global _OTC_OFFICIAL_RUNNING
        try:
            otc_date, rows = load_otc_official(day)
            if otc_date != day.isoformat() or not rows:
                return
            otc_quotes = {}
            for row in rows:
                previous = row["close"] - row["change"]
                otc_quotes[row["code"]] = _quote_from_close(
                    row["close"],
                    (row["change"] / previous * 100) if previous else 0.0,
                    row["trade_value"],
                    high=row["high"],
                    low=row["low"],
                    open_price=row["open"],
                )
            remember_official_close(day.isoformat(), "otc", otc_quotes, "official_close")
            if on_ready:
                on_ready()
        except NETWORK_ERRORS as exc:
            print(f"[tpex] official OTC close retry later: {exc}")
        finally:
            with _OTC_OFFICIAL_LOCK:
                _OTC_OFFICIAL_RUNNING = False

    threading.Thread(target=_run, daemon=True).start()


def load_official_close(day: date, companies: dict[str, dict], on_listed=None, on_otc=None, on_official=None) -> tuple[dict[str, dict], str, str, list[str], dict]:
    """Official whole-market close. Listed and OTC dates are checked separately."""
    notes = []
    quotes: dict[str, dict] = {}
    listed_date = ""
    otc_date = ""
    kept = kept_official_close(day.isoformat())
    if kept["listed"] and kept["listed_date"] == day.isoformat():
        quotes.update({code: dict(quote, source=quote.get("source") or "official_close") for code, quote in kept["listed"].items()})
        listed_date = kept["listed_date"]
        notes.append(f"上市官方收盤沿用已核對的 {listed_date} 資料，沒有重抓。")
        if on_listed:
            on_listed(dict(quotes), listed_date, list(notes))
    else:
        try:
            listed_date, rows = load_listed(day)
            if listed_date != day.isoformat():
                notes.append(f"上市官方收盤日期是 {listed_date}，不是要求的 {day.isoformat()}，沒有拿來當今天的資料。")
                listed_date = ""
            else:
                listed_quotes = {}
                for row in rows:
                    listed_quotes[row["code"]] = _quote_from_close(row["close"], row["change_pct"], row["trade_value"])
                quotes.update(listed_quotes)
                remember_official_close(day.isoformat(), "listed", listed_quotes, "official_close")
                if on_listed:
                    on_listed(dict(quotes), listed_date, list(notes))
        except NETWORK_ERRORS as exc:
            notes.append(f"上市官方收盤尚未取得（{exc}）")
    otc_source = ""
    if kept["otc"] and kept["otc_date"] == day.isoformat() and kept.get("otc_source") == "official_close":
        quotes.update({code: dict(quote, source="official_close") for code, quote in kept["otc"].items()})
        otc_date = kept["otc_date"]
        otc_source = "official_close"
        notes.append(f"上櫃官方收盤沿用已核對的 {otc_date} 資料，沒有重抓。")
    else:
        try:
            otc_date, rows = load_otc_official(day)
            otc_quotes = {}
            for row in rows:
                previous = row["close"] - row["change"]
                otc_quotes[row["code"]] = _quote_from_close(
                    row["close"],
                    (row["change"] / previous * 100) if previous else 0.0,
                    row["trade_value"],
                    high=row["high"],
                    low=row["low"],
                    open_price=row["open"],
                )
            quotes.update(otc_quotes)
            otc_source = "official_close"
            remember_official_close(day.isoformat(), "otc", otc_quotes, "official_close")
            if on_otc:
                on_otc(dict(quotes), otc_date, list(notes))
        except NETWORK_ERRORS as exc:
            notes.append(f"上櫃官方收盤尚未取得（{exc}）")
            start_official_otc_fetch(day, companies, on_ready=on_official)
        if otc_source != "official_close":
            try:
                fallback = load_otc_mis_fallback(day.isoformat(), companies)
            except NETWORK_ERRORS as fallback_exc:
                fallback = {}
                notes.append(f"上櫃 MIS 備援讀不到（{fallback_exc}）")
            if fallback:
                quotes.update(fallback)
                otc_date = day.isoformat()
                otc_source = "mis_fallback"
                notes.append("上櫃先用 MIS 最後成交價。沒有最後成交價的股票不算進漲跌。這不是櫃買官方收盤統計，官方檔到了會再換上。")
                if on_otc:
                    on_otc(dict(quotes), otc_date, list(notes))
    if listed_date and otc_source == "mis_fallback":
        notes.append(f"目前顯示 {listed_date} 上市官方收盤，上櫃是 MIS 最後行情，不是櫃買官方收盤。")
    elif listed_date and not otc_date:
        notes.append(f"目前顯示上市官方收盤 {listed_date}。上櫃官方收盤還沒對上同一天。")
    elif otc_date and not listed_date:
        notes.append(f"目前顯示上櫃官方收盤 {otc_date}。上市官方收盤還沒對上同一天。")
    elif listed_date and otc_date and otc_source == "official_close":
        notes.append(f"目前顯示 {listed_date} 上市與上櫃官方收盤。")
    if not quotes:
        raise RuntimeError("今日官方收盤尚未公布")
    coverage = coverage_report(companies, quotes, failed_batches=0, batch_count=0)
    coverage["source"] = "official_close" if otc_source != "mis_fallback" else "official_close+mis_otc"
    coverage["listed_date"] = listed_date
    coverage["otc_date"] = otc_date
    coverage["otc_source"] = otc_source
    if otc_source == "mis_fallback":
        coverage["no_last_trade"] = sum(
            1 for code, info in companies.items() if info.get("ex") == "otc" and code not in quotes
        )
    if listed_date and otc_date and listed_date != otc_date:
        coverage["trustworthy"] = False
        coverage["date_mismatch"] = True
    quote_date = listed_date or otc_date
    return quotes, quote_date, "收盤", notes, coverage


def missing_large_names(quotes: dict[str, dict], baseline: dict[str, float], companies: dict[str, dict], limit: int = 8) -> list[dict]:
    ranked = sorted(baseline.items(), key=lambda item: item[1], reverse=True)
    missing = []
    for code, value in ranked:
        if code in quotes or code not in companies:
            continue
        missing.append({
            "code": code,
            "name": companies[code].get("name") or code,
            "market": companies[code].get("market"),
            "prev_value": value,
        })
        if len(missing) >= limit:
            break
    return missing


def _seed_session_before(before_iso: str) -> dict | None:
    days = []
    if SEED_SESSIONS.exists():
        days.extend(SEED_SESSIONS.glob("*.json"))
    if SESSION_CACHE.exists():
        days.extend(SESSION_CACHE.glob("*.json"))
    best = None
    for path in days:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        day = payload.get("date") or path.stem
        if day < before_iso and payload.get("values") and (best is None or day > best["date"]):
            best = {"date": day, "values": payload["values"], "closes": payload.get("closes") or {}}
    return best


def load_baseline(before_iso: str) -> tuple[dict[str, float], str | None, list[str]]:
    """Per-stock trade value of the last session before `before_iso`."""
    seeded = _seed_session_before(before_iso)
    if seeded:
        return dict(seeded["values"]), seeded["date"], [
            f"前一交易日成交先用已保存的公開收盤資料，日期 {seeded['date']}。"
        ]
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


_CLOSE_LOCK = threading.Lock()
_CLOSE_KEEP: dict[str, dict] = {}
_CLOSE_QUOTE_LOCK = threading.Lock()
_CLOSE_QUOTES: dict[str, dict[str, dict]] = {}


def _quote_is_official(quote: dict | None) -> bool:
    return bool(quote) and quote.get("source") == "official_close"


def kept_close_quotes(day_iso: str) -> dict[str, dict]:
    with _CLOSE_QUOTE_LOCK:
        kept = _CLOSE_QUOTES.get(day_iso) or {}
        return {code: dict(quote) for code, quote in kept.items()}


def merge_same_day_close_quotes(day_iso: str, quotes: dict[str, dict]) -> tuple[dict[str, dict], int]:
    """Fill missing same-day closing quotes. Official quotes are never replaced by MIS."""
    merged = {code: dict(quote) for code, quote in (quotes or {}).items()}
    filled = 0
    with _CLOSE_QUOTE_LOCK:
        kept = _CLOSE_QUOTES.get(day_iso) or {}
        for code, old in kept.items():
            new = merged.get(code)
            if new is None:
                merged[code] = dict(old)
                filled += 1
                continue
            if _quote_is_official(old) and not _quote_is_official(new):
                merged[code] = dict(old)
        _CLOSE_QUOTES.clear()
        if day_iso:
            _CLOSE_QUOTES[day_iso] = {code: dict(quote) for code, quote in merged.items()}
    return merged, filled


def kept_official_close(day_iso: str) -> dict:
    with _CLOSE_LOCK:
        kept = _CLOSE_KEEP.get(day_iso) or {}
        return {
            "listed": dict(kept.get("listed") or {}),
            "otc": dict(kept.get("otc") or {}),
            "listed_date": kept.get("listed_date") or "",
            "otc_date": kept.get("otc_date") or "",
            "otc_source": kept.get("otc_source") or "",
        }


def remember_official_close(day_iso: str, market: str, quotes: dict, source: str) -> None:
    if not quotes:
        return
    with _CLOSE_LOCK:
        slot = _CLOSE_KEEP.setdefault(day_iso, {})
        previous = slot.get(market) or {}
        replacing_mis = market == "otc" and source == "official_close" and slot.get("otc_source") != "official_close"
        if previous and len(quotes) < len(previous) and not replacing_mis:
            return
        slot[market] = dict(quotes)
        slot[f"{market}_date"] = day_iso
        if market == "otc":
            slot["otc_source"] = source


def load_otc_mis_fallback(day_iso: str, companies: dict[str, dict]) -> dict[str, dict]:
    """Last MIS prints for OTC names. This is not the official TPEx close."""
    subset = {code: info for code, info in companies.items() if info.get("ex") == "otc"}
    if not subset:
        return {}
    quotes, quote_date, _time, _notes, _coverage = load_live_quotes(subset)
    if quote_date and quote_date != day_iso:
        return {}
    return {code: dict(quote, source="mis") for code, quote in quotes.items() if companies.get(code, {}).get("ex") == "otc"}


def _otc_field_index(fields: list) -> dict[str, int]:
    found = {}
    for index, name in enumerate(fields):
        key = str(name or "").replace("<br>", "").strip()
        if key and key not in found:
            found[key] = index
    return found


def load_otc_official(day: date) -> tuple[str, list[dict]]:
    """Official TPEx closes for one day, parsed by field name."""
    url = (
        "https://www.tpex.org.tw/www/zh-tw/afterTrading/otc"
        f"?date={day.year:04d}%2F{day.month:02d}%2F{day.day:02d}&type=EW&response=json"
    )
    payload = fetch_json(url, timeout=40)
    if not isinstance(payload, dict) or str(payload.get("stat") or "").lower() != "ok":
        raise RuntimeError("櫃買官方收盤尚未公布")
    raw_date = str(payload.get("date") or "")
    quote_date = f"{raw_date[:4]}-{raw_date[4:6]}-{raw_date[6:8]}" if len(raw_date) == 8 and raw_date.isdigit() else ""
    table = (payload.get("tables") or [{}])[0]
    table_date = roc_to_iso(str(table.get("date") or ""))
    if quote_date != day.isoformat() or (table_date and table_date != day.isoformat()):
        raise RuntimeError(f"櫃買官方收盤日期是 {quote_date or table_date or '未標示'}，不是 {day.isoformat()}")
    fields = _otc_field_index(table.get("fields") or [])
    required = ("代號", "收盤", "漲跌", "開盤", "最高", "最低", "成交金額(元)")
    missing = [name for name in required if name not in fields]
    if missing:
        raise RuntimeError("櫃買回應缺少欄位：" + "、".join(missing))
    rows = []
    for raw in table.get("data") or []:
        code = str(raw[fields["代號"]]).strip()
        close = parse_number(raw[fields["收盤"]])
        trade_value = parse_number(raw[fields["成交金額(元)"]])
        if not COMMON_CODE.match(code) or close <= 0 or trade_value <= 0:
            continue
        change = parse_number(raw[fields["漲跌"]])
        high = parse_number(raw[fields["最高"]]) or close
        low = parse_number(raw[fields["最低"]]) or close
        open_price = parse_number(raw[fields["開盤"]])
        rows.append(
            {
                "code": code,
                "close": close,
                "change": change,
                "open": open_price if open_price > 0 else None,
                "high": high,
                "low": low,
                "trade_value": trade_value,
            }
        )
    if len(rows) < OTC_MIN_UNIVERSE:
        raise RuntimeError("櫃買官方收盤檔數不足")
    return day.isoformat(), rows


def load_otc_session(day: date) -> tuple[str, dict[str, float], dict[str, float]]:
    """OTC trade value and close for one past session."""
    url = (
        "https://www.tpex.org.tw/www/zh-tw/afterTrading/dailyQuotes"
        f"?date={day.year:04d}%2F{day.month:02d}%2F{day.day:02d}&response=json"
    )
    payload = None
    last_error = None
    pool = ThreadPoolExecutor(max_workers=1)
    try:
        future = pool.submit(fetch_json, url, 60)
        payload = future.result(timeout=65)
    except Exception as exc:
        last_error = exc
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    if payload is None:
        raise last_error or RuntimeError("櫃買這天沒有資料")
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
    for candidate in (path, SEED_SESSIONS / f"{day.isoformat()}.json"):
        if not candidate.exists():
            continue
        try:
            cached = json.loads(candidate.read_text(encoding="utf-8"))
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
    candidates = [day for day in recent_days(22, start) if day.weekday() < 5]
    found = []
    seen = set()
    for day in candidates:
        session = load_session(day)
        if not session or session["date"] >= before_iso or session["date"] in seen:
            continue
        seen.add(session["date"])
        found.append(session)
        if len(found) >= count:
            break
    return found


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
    candidates = [day for day in recent_days(36, start) if day.weekday() < 5]
    found = []
    with ThreadPoolExecutor(max_workers=3) as pool:
        for payload in pool.map(load_margin_day, candidates):
            if payload and payload["date"] < before_iso:
                found.append(payload)
    found.sort(key=lambda item: item["date"], reverse=True)
    unique = []
    seen = set()
    for payload in found:
        if payload["date"] in seen:
            continue
        seen.add(payload["date"])
        unique.append(payload)
        if len(unique) >= count:
            break
    return unique


def _futures_pick(rows: list[dict], contract: str) -> dict | None:
    for row in rows:
        if row.get("ContractCode") == contract and row.get("Item") == "外資及陸資":
            return {
                "net_oi": int(parse_number(row.get("OpenInterest(Net)"))),
                "trade_net": int(parse_number(row.get("TradingVolume(Net)"))),
            }
    return None


def load_index_quote() -> dict:
    payload = fetch_mis_payload("tse_t00.tw", timeout=MIS_TIMEOUT)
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


def _read_index_seed() -> dict:
    if not SEED_INDEX_CLOSES.exists():
        return {}
    try:
        payload = json.loads(SEED_INDEX_CLOSES.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _seed_index_rows(market: str) -> list[dict]:
    rows = []
    for item in _read_index_seed().get(market) or []:
        day = str(item.get("date") or "")
        close = parse_number(item.get("close"))
        if day and close > 0:
            rows.append({"date": day, "close": close})
    rows.sort(key=lambda row: row["date"])
    return rows


def _merge_index_rows(base: list[dict], incoming: list[dict]) -> list[dict]:
    found = {row["date"]: row["close"] for row in base}
    for row in incoming:
        if row.get("date") and row.get("close"):
            found[row["date"]] = row["close"]
    return [{"date": day, "close": found[day]} for day in sorted(found)]


def _months_from(start_iso: str, today: date) -> list[date]:
    if start_iso:
        start = date.fromisoformat(start_iso).replace(day=1)
    else:
        start = today.replace(day=1)
        for _ in range(8):
            month = start.month - 1 or 12
            year = start.year if start.month > 1 else start.year - 1
            start = date(year, month, 1)
    months = []
    cursor = start
    end = today.replace(day=1)
    while cursor <= end:
        months.append(cursor)
        month = cursor.month + 1
        year = cursor.year + (1 if month == 13 else 0)
        cursor = date(year, 1 if month == 13 else month, 1)
    return months


def _fetch_twse_index_month(month: date) -> list[dict]:
    url = (
        "https://www.twse.com.tw/indicesReport/MI_5MINS_HIST"
        f"?response=json&date={month.strftime('%Y%m%d')}"
    )
    payload = fetch_json(url, timeout=20)
    if payload.get("stat") != "OK":
        raise RuntimeError(payload.get("stat") or "加權指數月資料尚未公布")
    rows = []
    for raw in payload.get("data") or []:
        day = roc_to_iso(str(raw[0]))
        close = parse_number(raw[4] if len(raw) > 4 else 0)
        if day and close > 0:
            rows.append({"date": day, "close": close})
    return rows


def _fetch_tpex_index_month(month: date) -> list[dict]:
    roc = f"{month.year - 1911}/{month.month:02d}/01"
    url = (
        "https://www.tpex.org.tw/web/stock/aftertrading/daily_trading_index/"
        f"st41_result.php?l=zh-tw&d={roc}&o=json"
    )
    payload = fetch_json(url, timeout=20)
    rows = []
    for table in payload.get("tables") or []:
        for item in table.get("data") or []:
            if not item:
                continue
            day = roc_to_iso(str(item[0]))
            close = parse_number(item[4] if len(item) > 4 else 0)
            if day and close > 0:
                rows.append({"date": day, "close": close})
    return rows


def load_twii_closes() -> list[dict]:
    """Daily TAIEX closes, oldest first. Seed covers history; only newer months are fetched."""
    rows = _seed_index_rows("tw")
    today = datetime.now(TW_TZ).date()
    if rows and rows[-1]["date"] >= today.isoformat() and len(rows) >= 60:
        return rows
    start = rows[-1]["date"] if rows else ""
    fetched = []
    errors = []
    for month in _months_from(start, today):
        try:
            fetched.extend(_fetch_twse_index_month(month))
        except NETWORK_ERRORS as exc:
            errors.append(str(exc))
    if fetched:
        rows = _merge_index_rows(rows, fetched)
    if len(rows) < 60:
        detail = errors[-1] if errors else "沒有可用的加權指數日線"
        raise RuntimeError(f"加權指數日線不夠，算不出均線（{detail}）")
    return rows


def load_otc_closes() -> list[dict]:
    """Daily TPEx index closes, oldest first. Seed covers history; only newer months are fetched."""
    rows = _seed_index_rows("otc")
    today = datetime.now(TW_TZ).date()
    if rows and rows[-1]["date"] >= today.isoformat() and len(rows) >= 60:
        return rows
    start = rows[-1]["date"] if rows else ""
    fetched = []
    errors = []
    for month in _months_from(start, today):
        try:
            fetched.extend(_fetch_tpex_index_month(month))
        except NETWORK_ERRORS as exc:
            errors.append(str(exc))
    if fetched:
        rows = _merge_index_rows(rows, fetched)
    if len(rows) < 60:
        detail = errors[-1] if errors else "沒有可用的櫃買指數日線"
        raise RuntimeError(f"櫃買指數日線不夠，算不出均線（{detail}）")
    return rows
