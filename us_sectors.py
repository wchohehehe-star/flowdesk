"""US sector money flow from the SPDR sector ETFs and their largest holdings."""

from __future__ import annotations

import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

from common import CACHE, NETWORK_ERRORS, TW_TZ, fetch_json

CACHE_SECONDS = 300
BENCHMARK = "SPY"
WINDOWS = (1, 5, 20)
INFLOW_CMF = 0.05

SECTORS = [
    ("XLK", "科技", ["AAPL", "MSFT", "NVDA", "AVGO", "ORCL", "CRM", "AMD", "ADBE", "CSCO", "QCOM"]),
    ("SMH", "半導體", ["NVDA", "TSM", "AVGO", "AMD", "ASML", "MU", "INTC", "AMAT", "LRCX", "QCOM"]),
    ("XLC", "通訊服務", ["META", "GOOGL", "NFLX", "TMUS", "DIS", "VZ", "T", "CMCSA"]),
    ("XLY", "非必需消費", ["AMZN", "TSLA", "HD", "MCD", "BKNG", "LOW", "TJX", "NKE", "SBUX"]),
    ("XLP", "必需消費", ["COST", "WMT", "PG", "KO", "PEP", "PM", "MDLZ", "CL"]),
    ("XLE", "能源", ["XOM", "CVX", "COP", "EOG", "SLB", "MPC", "PSX", "OXY"]),
    ("XLF", "金融", ["BRK-B", "JPM", "V", "MA", "BAC", "WFC", "GS", "MS", "AXP"]),
    ("XLV", "醫療保健", ["LLY", "UNH", "JNJ", "ABBV", "MRK", "TMO", "ABT", "ISRG", "AMGN"]),
    ("XLI", "工業", ["GE", "CAT", "RTX", "UBER", "HON", "BA", "UNP", "DE", "LMT"]),
    ("XLB", "原物料", ["LIN", "SHW", "APD", "ECL", "FCX", "NEM", "DOW"]),
    ("XLRE", "房地產", ["PLD", "AMT", "EQIX", "WELL", "SPG", "O", "PSA"]),
    ("XLU", "公用事業", ["NEE", "SO", "DUK", "CEG", "VST", "AEP", "SRE"]),
]


def fetch_bars(symbol: str) -> dict:
    path = urllib.parse.quote(symbol)
    last_error = None
    for host in ("query1", "query2"):
        url = f"https://{host}.finance.yahoo.com/v8/finance/chart/{path}?range=3mo&interval=1d"
        try:
            result = fetch_json(url, timeout=20)["chart"]["result"][0]
            break
        except NETWORK_ERRORS as exc:
            last_error = exc
            time.sleep(0.3)
    else:
        raise RuntimeError(f"{symbol}: {last_error}")
    quote = result["indicators"]["quote"][0]
    bars = []
    for i, stamp in enumerate(result.get("timestamp") or []):
        high, low, close, volume = (quote[key][i] for key in ("high", "low", "close", "volume"))
        if None in (high, low, close, volume):
            continue
        bars.append((stamp, high, low, close, volume))
    meta = result.get("meta") or {}
    return {
        "bars": bars,
        "name": meta.get("shortName") or meta.get("longName") or symbol,
        "gmtoffset": meta.get("gmtoffset") or 0,
        "period": (meta.get("currentTradingPeriod") or {}).get("regular") or {},
    }


def window_stats(bars: list[tuple], n: int) -> dict | None:
    if len(bars) < n + 1:
        return None
    segment = bars[-n:]
    money_volume = flow = volume_total = cmf_volume = 0.0
    for _, high, low, close, volume in segment:
        mfm = ((close - low) - (high - close)) / (high - low) if high > low else 0.0
        dollars = volume * (high + low + close) / 3
        money_volume += dollars
        flow += mfm * dollars
        cmf_volume += mfm * volume
        volume_total += volume
    return {
        "ret": (bars[-1][3] / bars[-1 - n][3] - 1) * 100,
        "cmf": cmf_volume / volume_total if volume_total else 0.0,
        "flow": flow,
        "dollars": money_volume,
    }


def symbol_metrics(symbol: str, data: dict, bench_ret20: float | None) -> dict:
    bars = data["bars"]
    stats = {n: window_stats(bars, n) for n in WINDOWS}
    volumes = [bar[4] for bar in bars[-21:-1]]
    avg_volume = sum(volumes) / len(volumes) if volumes else 0
    ret20 = stats[20]["ret"] if stats[20] else None
    row = {
        "symbol": symbol,
        "name": data["name"],
        "price": round(bars[-1][3], 2) if bars else None,
        "rvol": round(bars[-1][4] / avg_volume, 2) if avg_volume else None,
        "rs20": round(ret20 - bench_ret20, 2) if ret20 is not None and bench_ret20 is not None else None,
    }
    for n in WINDOWS:
        s = stats[n]
        row[f"ret{n}"] = round(s["ret"], 2) if s else None
        row[f"cmf{n}"] = round(s["cmf"], 3) if s else None
        row[f"flow{n}"] = round(s["flow"]) if s else None
        row[f"dollars{n}"] = round(s["dollars"]) if s else None
    return row


def us_signal(row: dict) -> str:
    cmf, ret = row.get("cmf5"), row.get("ret5")
    if cmf is None or ret is None:
        return "neutral"
    if cmf >= INFLOW_CMF and ret > 0:
        return "inflow"
    if cmf <= -INFLOW_CMF and ret < 0:
        return "outflow"
    return "neutral"


def is_us_pick(row: dict) -> bool:
    return (
        (row.get("cmf5") or 0) >= INFLOW_CMF
        and (row.get("ret5") or 0) > 0
        and (row.get("rs20") or 0) > 0
        and (row.get("rvol") or 0) >= 0.9
    )


def us_reasons(row: dict) -> list[str]:
    return [
        f"5 日資金流強度 {row['cmf5']:+.2f}（收在高檔的量較多）",
        f"5 日漲 {row['ret5']:+.2f}%，20 日比大盤強 {row['rs20']:+.2f} 個百分點",
        f"今日量是 20 日均量的 {row['rvol']:.1f} 倍",
    ]


def market_clock(sample: dict) -> tuple[str | None, bool]:
    bars = sample["bars"]
    if not bars:
        return None, False
    local = timezone(timedelta(seconds=sample["gmtoffset"]))
    last_day = datetime.fromtimestamp(bars[-1][0], local).date().isoformat()
    period = sample["period"]
    now = time.time()
    live = bool(period) and period.get("start", 0) <= now < period.get("end", 0)
    return last_day, live


def build_us_sectors() -> dict:
    symbols = [BENCHMARK] + [etf for etf, _, _ in SECTORS]
    for _, _, holdings in SECTORS:
        symbols += [s for s in holdings if s not in symbols]
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = dict(zip(symbols, pool.map(_safe_fetch, symbols)))
    data = {s: r for s, r in results.items() if isinstance(r, dict)}
    failed = [s for s, r in results.items() if not isinstance(r, dict)]
    if BENCHMARK not in data:
        raise RuntimeError("讀不到美股大盤（SPY）資料，可能是 Yahoo Finance 暫時限流")

    bench = symbol_metrics(BENCHMARK, data[BENCHMARK], None)
    bench_ret20 = bench["ret20"]
    bench["rs20"] = 0.0
    metrics = {s: symbol_metrics(s, d, bench_ret20) for s, d in data.items()}

    sectors = []
    for etf, label, holdings in SECTORS:
        if etf not in metrics:
            continue
        row = dict(metrics[etf], label=label)
        row["signal"] = us_signal(row)
        stocks = [metrics[s] for s in holdings if s in metrics]
        stocks.sort(key=lambda s: s.get("cmf5") or 0, reverse=True)
        picks = [dict(s, reasons=us_reasons(s)) for s in stocks if is_us_pick(s)]
        row["stocks"] = stocks
        row["picks"] = picks[:5]
        sectors.append(row)
    sectors.sort(key=lambda s: s.get("cmf5") or 0, reverse=True)

    last_day, live = market_clock(data[BENCHMARK])
    notes = [f"這幾檔沒讀到：{', '.join(failed)}"] if failed else []
    return {
        "market": "us",
        "generated_at": datetime.now(TW_TZ).strftime("%Y-%m-%d %H:%M:%S"),
        "last_day": last_day,
        "live": live,
        "benchmark": bench,
        "notes": notes,
        "sectors": sectors,
    }


def _safe_fetch(symbol: str):
    try:
        return fetch_bars(symbol)
    except NETWORK_ERRORS as exc:
        return str(exc)


def get_us_sectors() -> dict:
    return CACHE.get("us:sectors", CACHE_SECONDS, build_us_sectors)
