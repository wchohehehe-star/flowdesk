"""US sector money flow from the SPDR sector ETFs and their largest holdings."""

from __future__ import annotations

import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

from common import CACHE, NETWORK_ERRORS, TW_TZ, fetch_json

CACHE_SECONDS = 300
BENCHMARK = "SPY"
WINDOWS = tuple(range(1, 11))
RETURN_WINDOWS = WINDOWS + (20,)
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

# Finer industry ETFs. A stock can sit in more than one group.
FINE = [
    ("SMH", "半導體", ["NVDA", "TSM", "AVGO", "AMD", "ASML", "MU", "AMAT", "LRCX", "QCOM", "INTC"]),
    ("IGV", "軟體", ["MSFT", "ORCL", "CRM", "ADBE", "NOW", "INTU", "PANW", "SNPS", "CDNS", "ADSK"]),
    ("SKYY", "雲端", ["AMZN", "MSFT", "GOOGL", "NET", "SNOW", "DDOG", "MDB", "ESTC", "TEAM", "ZS"]),
    ("CIBR", "資安", ["CRWD", "PANW", "FTNT", "ZS", "OKTA", "NET", "S", "CYBR", "QLYS", "TENB"]),
    ("FDN", "網路平台", ["META", "GOOGL", "AMZN", "NFLX", "BKNG", "ABNB", "UBER", "DASH", "SHOP", "MELI"]),
    ("AIQ", "人工智慧", ["NVDA", "MSFT", "GOOGL", "AMZN", "META", "AVGO", "PLTR", "AMD", "ORCL", "CRM"]),
    ("BOTZ", "機器人", ["ISRG", "NVDA", "ABBNY", "ROK", "TER", "PATH", "CGNX", "SYM", "DE", "EMR"]),
    ("XBI", "生技", ["VRTX", "REGN", "AMGN", "GILD", "BIIB", "MRNA", "ALNY", "BMRN", "INCY", "EXEL"]),
    ("IHI", "醫療器材", ["ISRG", "ABT", "SYK", "BSX", "MDT", "EW", "DXCM", "IDXX", "ZBH", "BDX"]),
    ("ITA", "國防航太", ["GE", "RTX", "LMT", "NOC", "GD", "BA", "LHX", "HWM", "TDG", "AXON"]),
    ("KRE", "區域銀行", ["FITB", "HBAN", "RF", "CFG", "KEY", "MTB", "TFC", "WAL", "ZION", "CMA"]),
    ("KIE", "保險", ["BRK-B", "PGR", "CB", "TRV", "ALL", "AIG", "MET", "AFL", "PRU", "HIG"]),
    ("ITB", "住宅營建", ["DHI", "LEN", "NVR", "PHM", "TOL", "BLDR", "SHW", "HD", "LOW", "MAS"]),
    ("XRT", "零售", ["AMZN", "WMT", "COST", "TGT", "HD", "LOW", "TJX", "ROST", "DG", "BBY"]),
    ("IYT", "運輸", ["UNP", "UPS", "CSX", "NSC", "FDX", "ODFL", "DAL", "UAL", "JBHT", "CHRW"]),
    ("JETS", "航空", ["DAL", "UAL", "AAL", "LUV", "ALK", "JBLU", "SKYW", "CPA", "RYAAY", "BA"]),
    ("XME", "金屬礦業", ["FCX", "NEM", "STLD", "NUE", "CLF", "AA", "SCCO", "MP", "RGLD", "HL"]),
    ("GDX", "金礦", ["NEM", "GOLD", "AEM", "WPM", "FNV", "KGC", "AU", "GFI", "AGI", "RGLD"]),
    ("COPX", "銅礦", ["FCX", "SCCO", "TECK", "BHP", "RIO", "AA", "HBM", "ERO", "IE", "TGB"]),
    ("TAN", "太陽能", ["FSLR", "ENPH", "SEDG", "RUN", "NXT", "ARRY", "CSIQ", "JKS", "DQ", "SHLS"]),
    ("URA", "鈾與核能", ["CCJ", "NXE", "UEC", "LEU", "OKLO", "SMR", "BWXT", "DNN", "UUUU", "URG"]),
    ("LIT", "鋰電池", ["ALB", "SQM", "TSLA", "ENS", "LAC", "SGML", "QS", "ENVX", "SLI", "FLNC"]),
    ("XOP", "油氣探勘", ["COP", "EOG", "OXY", "DVN", "FANG", "APA", "CTRA", "OVV", "EQT", "SM"]),
    ("OIH", "油服", ["SLB", "HAL", "BKR", "NOV", "FTI", "WFRD", "LBRT", "HP", "RIG", "PTEN"]),
    ("PAVE", "基礎建設", ["CAT", "DE", "URI", "VMC", "MLM", "PWR", "ETN", "PH", "EME", "J"]),
    ("GRID", "電網設備", ["ETN", "PWR", "HUBB", "AME", "EMR", "ROK", "ABBNY", "NVT", "GNRC", "VRT"]),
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
    stats = {n: window_stats(bars, n) for n in RETURN_WINDOWS}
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
    for n in RETURN_WINDOWS:
        s = stats[n]
        row[f"ret{n}"] = round(s["ret"], 2) if s else None
        row[f"cmf{n}"] = round(s["cmf"], 3) if s else None
        row[f"flow{n}"] = round(s["flow"]) if s else None
        row[f"dollars{n}"] = round(s["dollars"]) if s else None
    return row


def dollar_volume(bar: tuple) -> float:
    _, high, low, close, volume = bar
    return volume * (high + low + close) / 3


def daily_pressure(bars: list[tuple], n: int = 10) -> list[float]:
    path = []
    for _, high, low, close, _volume in bars[-n:]:
        mfm = ((close - low) - (high - close)) / (high - low) if high > low else 0.0
        path.append(round(mfm, 3))
    return path


def share_windows(bars: list[tuple], spy_bars: list[tuple]) -> tuple[list, list]:
    spy = {stamp: dollar_volume((stamp, high, low, close, volume)) for stamp, high, low, close, volume in spy_bars}
    shares = []
    for stamp, high, low, close, volume in bars:
        base = spy.get(stamp)
        if not base:
            continue
        shares.append(dollar_volume((stamp, high, low, close, volume)) / base * 100)
    if not shares:
        return [], []
    today = shares[-1]
    deltas = []
    path = []
    for n in WINDOWS:
        if len(shares) <= n:
            deltas.append(None)
            path.append(None)
            continue
        earlier = shares[-1 - n]
        deltas.append(round(today - earlier, 2))
        path.append(round(earlier, 2))
    return deltas, path


def attach_flow(row: dict, bars: list[tuple], spy_bars: list[tuple]) -> dict:
    deltas, path = share_windows(bars, spy_bars)
    row["share_deltas"] = deltas
    row["share_path"] = path
    row["cmf_path"] = daily_pressure(bars, 10)
    row["share"] = None
    if bars and spy_bars:
        spy_last = dollar_volume(spy_bars[-1])
        if spy_last:
            row["share"] = round(dollar_volume(bars[-1]) / spy_last * 100, 2)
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
    groups = SECTORS + FINE
    symbols = [BENCHMARK]
    for etf, _, holdings in groups:
        if etf not in symbols:
            symbols.append(etf)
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

    spy_bars = data[BENCHMARK]["bars"]

    def pack(group_list):
        packed = []
        for etf, label, holdings in group_list:
            if etf not in metrics or etf not in data:
                continue
            row = attach_flow(dict(metrics[etf], label=label), data[etf]["bars"], spy_bars)
            row["signal"] = us_signal(row)
            stocks = [metrics[s] for s in holdings if s in metrics]
            stocks.sort(key=lambda s: s.get("cmf5") or 0, reverse=True)
            picks = [dict(s, reasons=us_reasons(s)) for s in stocks if is_us_pick(s)]
            leader_src = max(stocks, key=lambda s: s.get("dollars1") or 0) if stocks else None
            row["leader"] = None if leader_src is None else {
                "symbol": leader_src["symbol"],
                "name": leader_src["name"],
                "ret1": leader_src.get("ret1"),
                "dollars": leader_src.get("dollars1"),
            }
            row["stocks"] = stocks
            row["picks"] = picks[:5]
            packed.append(row)
        packed.sort(key=lambda s: s.get("cmf5") or 0, reverse=True)
        return packed

    sectors = pack(SECTORS)
    fine = pack(FINE)

    last_day, live = market_clock(data[BENCHMARK])
    notes = [f"這幾檔沒讀到：{', '.join(failed)}"] if failed else []
    cmf_vals = [s["cmf5"] for s in sectors if s.get("cmf5") is not None]
    avg_cmf = sum(cmf_vals) / len(cmf_vals) if cmf_vals else 0.0
    pos_ratio = (sum(1 for x in cmf_vals if x > 0) / len(cmf_vals) * 100) if cmf_vals else 50.0
    spy_score = max(0.0, min(100.0, 50.0 + (bench.get("ret5") or 0.0) * 8.0))
    cmf_score = max(0.0, min(100.0, 50.0 + avg_cmf * 200.0))
    t_score = round(pos_ratio * 0.4 + cmf_score * 0.35 + spy_score * 0.25)
    if t_score >= 70:
        t_label, t_advice = "偏熱", "多頭強勢，資金廣泛流入，留意追高風險"
    elif t_score >= 55:
        t_label, t_advice = "偏多", "資金偏正向，適合從流入板塊挑強於大盤的領漲股"
    elif t_score >= 45:
        t_label, t_advice = "中性", "板塊輪動分歧，只挑最強族群"
    elif t_score >= 30:
        t_label, t_advice = "偏弱", "資金偏保守，減少追價"
    else:
        t_label, t_advice = "偏冷", "賣壓普遍，建議先觀望"
    return {
        "market": "us",
        "generated_at": datetime.now(TW_TZ).strftime("%Y-%m-%d %H:%M:%S"),
        "last_day": last_day,
        "live": live,
        "benchmark": bench,
        "temperature": {"score": t_score, "label": t_label, "advice": t_advice},
        "notes": notes,
        "sectors": sectors,
        "fine": fine,
        "history_days": 10,
    }


def _safe_fetch(symbol: str):
    try:
        return fetch_bars(symbol)
    except NETWORK_ERRORS as exc:
        return str(exc)


def get_us_sectors() -> dict:
    return CACHE.get("us:sectors", CACHE_SECONDS, build_us_sectors)
