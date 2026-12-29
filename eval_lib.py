"""Look-ahead-safe returns, costs, and uncertainty for signal evaluation.

These helpers are deliberately independent of the live site so tests can lock
the timing and cost rules without fetching market data.
"""

from __future__ import annotations

import math
import random
from collections import defaultdict
from statistics import mean, median
from typing import Iterable

# Taiwan cash equities: 0.1425% commission each side + 0.3% sell tax, before discounts.
TW_ROUND_TRIP_PCT = 0.585
# US liquid stocks/ETFs: commission assumed 0; 5 bp each side for spread/slippage.
US_ROUND_TRIP_PCT = 0.10
HORIZONS = (5, 20)
BOOTSTRAP_DRAWS = 2000
BOOTSTRAP_SEED = 7


def net_return(gross_pct: float, cost_pct: float) -> float:
    return gross_pct - cost_pct


def forward_from_next_open(
    bars: list[dict],
    signal_index: int,
    horizon: int,
    *,
    open_key: str = "open",
    close_key: str = "close",
) -> float | None:
    """Buy the next bar's open after `signal_index`; sell the close `horizon` sessions later.

    Session counting: entry day is session 1, so a 5-day hold that starts at T+1
    open exits at the close of T+5. The signal bar's own open/close is never used
    as a fill. Missing next-open or a non-positive price returns None.
    """
    if horizon < 1 or signal_index < 0:
        return None
    entry_index = signal_index + 1
    exit_index = signal_index + horizon
    if entry_index >= len(bars) or exit_index >= len(bars):
        return None
    entry = bars[entry_index].get(open_key)
    exit_price = bars[exit_index].get(close_key)
    if entry is None or exit_price is None:
        return None
    try:
        entry_f = float(entry)
        exit_f = float(exit_price)
    except (TypeError, ValueError):
        return None
    if entry_f <= 0 or exit_f <= 0:
        return None
    return (exit_f / entry_f - 1.0) * 100.0


def next_session_index(calendar: list[str], signal_date: str) -> int | None:
    """Index of the first calendar session strictly after `signal_date`."""
    for i, day in enumerate(calendar):
        if day > signal_date:
            return i
    return None


def assert_no_same_bar_fill(signal_date: str, entry_date: str) -> None:
    if entry_date <= signal_date:
        raise AssertionError(
            f"entry {entry_date} is not after signal publication date {signal_date}"
        )


def date_level_means(trades: list[dict], key: str) -> list[tuple[str, float]]:
    grouped: dict[str, list[float]] = defaultdict(list)
    for trade in trades:
        value = trade.get(key)
        if value is None:
            continue
        grouped[str(trade["date"])].append(float(value))
    return [(day, mean(vals)) for day, vals in sorted(grouped.items())]


def max_drawdown_pct(returns_pct: Iterable[float]) -> float | None:
    equity = 1.0
    peak = 1.0
    worst = 0.0
    seen = False
    for ret in returns_pct:
        seen = True
        equity *= 1.0 + float(ret) / 100.0
        if equity > peak:
            peak = equity
        dd = (equity / peak - 1.0) * 100.0
        if dd < worst:
            worst = dd
    return round(worst, 4) if seen else None


def block_bootstrap_mean_ci(
    values: list[float],
    block_size: int,
    *,
    draws: int = BOOTSTRAP_DRAWS,
    seed: int = BOOTSTRAP_SEED,
    alpha: float = 0.05,
) -> dict:
    """Percentile CI for the mean of a date-ordered series, using moving blocks."""
    n = len(values)
    if n == 0:
        return {"n": 0, "mean": None, "ci_low": None, "ci_high": None, "block_size": block_size}
    point = mean(values)
    if n == 1:
        return {
            "n": 1,
            "mean": round(point, 4),
            "ci_low": None,
            "ci_high": None,
            "block_size": block_size,
        }
    width = max(1, min(block_size, n))
    n_blocks = math.ceil(n / width)
    rng = random.Random(seed)
    stats = []
    last_start = n - width
    for _ in range(draws):
        sample: list[float] = []
        for _b in range(n_blocks):
            start = rng.randint(0, last_start)
            sample.extend(values[start : start + width])
        sample = sample[:n]
        stats.append(mean(sample))
    stats.sort()
    lo_i = int(math.floor((alpha / 2) * (draws - 1)))
    hi_i = int(math.ceil((1 - alpha / 2) * (draws - 1)))
    return {
        "n": n,
        "mean": round(point, 4),
        "ci_low": round(stats[lo_i], 4),
        "ci_high": round(stats[hi_i], 4),
        "block_size": width,
        "draws": draws,
    }


def summarize_trades(
    trades: list[dict],
    *,
    horizon: int,
    cost_pct: float,
    excess_key: str = "excess_ew",
) -> dict:
    """Date-level summary. Overlap is handled by bootstrapping signal dates."""
    rows = [t for t in trades if t.get("gross") is not None]
    empty = {
        "horizon": horizon,
        "signal_dates": 0,
        "trades": 0,
        "mean_gross": None,
        "median_gross": None,
        "mean_net": None,
        "median_net": None,
        "mean_excess_ew": None,
        "median_excess_ew": None,
        "mean_excess_mkt": None,
        "hit_rate_net": None,
        "hit_rate_excess_ew": None,
        "date_mean_net": None,
        "date_mean_excess_ew": None,
        "date_median_excess_ew": None,
        "ci_excess_ew": None,
        "worst_date_excess_ew": None,
        "worst_month_excess_ew": None,
        "drawdown_nonoverlap_net": None,
        "cost_pct": cost_pct,
    }
    if not rows:
        return empty

    for row in rows:
        row["net"] = net_return(row["gross"], cost_pct)

    dates = date_level_means(rows, "net")
    excess_ew_dates = date_level_means(
        [t for t in rows if t.get(excess_key) is not None], excess_key
    )
    excess_mkt_dates = date_level_means(
        [t for t in rows if t.get("excess_mkt") is not None], "excess_mkt"
    )
    date_nets = [v for _, v in dates]
    date_ex = [v for _, v in excess_ew_dates]
    ci = block_bootstrap_mean_ci(date_ex, block_size=horizon) if date_ex else None

    months: dict[str, list[float]] = defaultdict(list)
    for day, value in excess_ew_dates:
        months[day[:7]].append(value)
    month_means = [mean(v) for v in months.values()] if months else []

    # Non-overlapping path: take every `horizon` signal dates so holds do not stack.
    nonoverlap = date_nets[::horizon] if date_nets else []

    hits_net = sum(1 for t in rows if t["net"] > 0)
    excess_rows = [t for t in rows if t.get(excess_key) is not None]
    hits_ex = sum(1 for t in excess_rows if t[excess_key] > 0)

    return {
        "horizon": horizon,
        "signal_dates": len(dates),
        "trades": len(rows),
        "mean_gross": round(mean(t["gross"] for t in rows), 4),
        "median_gross": round(median(t["gross"] for t in rows), 4),
        "mean_net": round(mean(t["net"] for t in rows), 4),
        "median_net": round(median(t["net"] for t in rows), 4),
        "mean_excess_ew": round(mean(t[excess_key] for t in excess_rows), 4) if excess_rows else None,
        "median_excess_ew": round(median(t[excess_key] for t in excess_rows), 4) if excess_rows else None,
        "mean_excess_mkt": round(mean(t["excess_mkt"] for t in rows if t.get("excess_mkt") is not None), 4)
        if any(t.get("excess_mkt") is not None for t in rows)
        else None,
        "hit_rate_net": round(hits_net / len(rows) * 100, 2),
        "hit_rate_excess_ew": round(hits_ex / len(excess_rows) * 100, 2) if excess_rows else None,
        "date_mean_net": round(mean(date_nets), 4) if date_nets else None,
        "date_mean_excess_ew": round(mean(date_ex), 4) if date_ex else None,
        "date_median_excess_ew": round(median(date_ex), 4) if date_ex else None,
        "date_mean_excess_mkt": round(mean(v for _, v in excess_mkt_dates), 4) if excess_mkt_dates else None,
        "ci_excess_ew": ci,
        "worst_date_excess_ew": round(min(date_ex), 4) if date_ex else None,
        "worst_month_excess_ew": round(min(month_means), 4) if month_means else None,
        "drawdown_nonoverlap_net": max_drawdown_pct(nonoverlap),
        "cost_pct": cost_pct,
        "first_date": dates[0][0] if dates else None,
        "last_date": dates[-1][0] if dates else None,
    }


def chronological_split(dates: list[str], oos_start: str) -> tuple[list[str], list[str]]:
    ordered = sorted(set(dates))
    ins = [d for d in ordered if d < oos_start]
    oos = [d for d in ordered if d >= oos_start]
    return ins, oos


def verdict_from_oos(
    summary: dict,
    *,
    min_dates: int,
    min_trades: int,
) -> str:
    """Pre-registered verdict. Thresholds are not fit on the test window."""
    if summary.get("signal_dates", 0) < min_dates or summary.get("trades", 0) < min_trades:
        return "資料不足"
    ci = summary.get("ci_excess_ew") or {}
    mean_ex = summary.get("date_mean_excess_ew")
    lo = ci.get("ci_low")
    if mean_ex is None or lo is None:
        return "資料不足"
    if mean_ex > 0 and lo > 0:
        return "有效"
    return "看不出優勢"


def permutation_pvalue(observed: float, null_draws: list[float], *, greater: bool = True) -> float | None:
    if not null_draws:
        return None
    if greater:
        hits = sum(1 for x in null_draws if x >= observed)
    else:
        hits = sum(1 for x in null_draws if x <= observed)
    return round((hits + 1) / (len(null_draws) + 1), 4)
