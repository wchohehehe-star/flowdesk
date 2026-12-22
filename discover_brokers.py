"""Resumable offline builder for stock-specific high-win-rate broker pairs.

Run in batches (can be spread across days without hitting rate limits):
    python discover_brokers.py --batch 30

Progress is saved after every stock to `.cache/broker_discovery_progress.json`,
and the filtered golden pairs are exported to `special_brokers.json` (which the
web app uses for fast daily monitoring).
"""

from __future__ import annotations

import argparse
import json
import time
from datetime import datetime, timedelta
from pathlib import Path
from statistics import mean

from common import TW_TZ
from tw_brokers import build_broker_report
from tw_sectors import get_tw_sectors

ROOT = Path(__file__).resolve().parent
PROGRESS_FILE = ROOT / ".cache" / "broker_discovery_progress_v2.json"
OUTPUT_FILE = ROOT / "special_brokers.json"


def _load_progress() -> dict:
    if PROGRESS_FILE.exists():
        return json.loads(PROGRESS_FILE.read_text(encoding="utf-8"))
    return {"scanned": {}, "updated_at": None}


def _save_progress(prog: dict) -> None:
    PROGRESS_FILE.parent.mkdir(parents=True, exist_ok=True)
    prog["updated_at"] = datetime.now(TW_TZ).strftime("%Y-%m-%d %H:%M:%S")
    PROGRESS_FILE.write_text(json.dumps(prog, ensure_ascii=False), encoding="utf-8")


def _universe_from_live(min_val: float, max_val: float) -> list[dict]:
    tw = get_tw_sectors()
    seen = set()
    stocks = []
    for sector in tw["sectors"]:
        for s in sector["stocks"]:
            code = s["code"]
            if code in seen:
                continue
            seen.add(code)
            val = s.get("value") or 0
            if min_val <= val <= max_val:
                stocks.append({
                    "code": code,
                    "name": s["name"],
                    "sector": sector["name"],
                    "value": val,
                })
    stocks.sort(key=lambda x: x["value"], reverse=True)
    return stocks


def _universe_from_prev_day(min_val: float, max_val: float) -> list[dict]:
    """Used before the open, when live quotes have no trade value yet."""
    from tw_data import load_baseline, load_companies

    before = (datetime.now(TW_TZ).date() + timedelta(days=1)).isoformat()
    values, base_date, _notes = load_baseline(before)
    companies, _ = load_companies()
    stocks = []
    for code, val in values.items():
        if not (min_val <= val <= max_val):
            continue
        info = companies.get(code) or {}
        stocks.append({
            "code": code,
            "name": info.get("name") or code,
            "sector": info.get("industry") or "其他",
            "value": val,
        })
    stocks.sort(key=lambda x: x["value"], reverse=True)
    print(f"用前一交易日 {base_date} 的成交金額篩大小（{len(stocks)} 檔）", flush=True)
    return stocks


def _build_universe(min_val: float, max_val: float) -> list[dict]:
    # Always size stocks by the previous full session. Intraday value before the
    # close makes mega-caps look mid-sized, so they would be scanned by mistake.
    try:
        return _universe_from_prev_day(min_val, max_val)
    except Exception as exc:
        print(f"前一交易日成交讀取失敗（{exc}），改用即時成交", flush=True)
        return _universe_from_live(min_val, max_val)


def _export_special_pairs(prog: dict) -> list[dict]:
    scanned = prog.get("scanned", {})
    broker_pool: dict[str, list[tuple[str, float]]] = {}
    for code, entry in scanned.items():
        for b in entry.get("brokers", []):
            score = b.get("dormant_exwin3")
            if score is not None and b.get("dormant_event_n", 0) >= 3:
                broker_pool.setdefault(b["name"], []).append((code, score))

    pairs = []
    for code, entry in scanned.items():
        for b in entry.get("brokers", []):
            ev_win = b.get("dormant_exwin3")
            ev_avg = b.get("dormant_exwavg3")
            cont = b.get("dormant_cont_given3")
            ev_n = b.get("dormant_event_n", 0)
            if (
                ev_win is not None
                and 4 <= ev_n <= 40
                and b.get("dormant_buy_days", 999) <= 220
                and b.get("dormant_thresh", 0) >= 10
                and ev_win >= 65.0
                and (ev_avg or 0) >= 2.5
                and (b.get("dormant_buy_total") is None or b.get("dormant_buy_total", 0) >= 1000)
                and (b.get("dormant_max_buy") is None or b.get("dormant_max_buy", 0) >= 100)
                and (cont is not None and cont >= 60.0)
            ):
                others = [w for c, w in broker_pool.get(b["name"], []) if c != code]
                other_avg = round(mean(others), 1) if others else None
                specificity = round(ev_win - other_avg, 1) if other_avg is not None else None
                if specificity is None or specificity < 5.0:
                    continue
                pairs.append({
                    "code": code,
                    "name": entry["name"],
                    "sector": entry.get("sector", ""),
                    "broker": b["name"],
                    "b": b.get("b", ""),
                    "bhid": b.get("bhid", ""),
                    "type": "dormant",
                    "big_thresh3": b.get("dormant_thresh"),
                    "big_n3": ev_n,
                    "big_exwin3": ev_win,
                    "big_exwavg3": ev_avg,
                    "fast3": b.get("dormant_fast3"),
                    "cont_given3": cont,
                    "cont_rate": b.get("dormant_cont_rate"),
                    "weak_big_exwin3": b.get("dormant_weak_exwin3"),
                    "weak_big_n3": b.get("dormant_weak_n"),
                    "buy_days_5y": b.get("dormant_buy_days"),
                    "avg_gap": b.get("dormant_avg_gap"),
                    "last_buy_date": b.get("dormant_last_date"),
                    "quiet_now": b.get("dormant_quiet_now"),
                    "buy_total_5y": b.get("dormant_buy_total"),
                    "max_buy_5y": b.get("dormant_max_buy"),
                    "total_net_5y": b.get("dormant_total_net"),
                    "other_avg": other_avg,
                    "specificity": specificity,
                })

    pairs.sort(
        key=lambda x: (
            x["specificity"] if x["specificity"] is not None else 0,
            x["big_exwin3"],
            x["cont_given3"] or 0,
        ),
        reverse=True,
    )
    out = {
        "generated_at": datetime.now(TW_TZ).strftime("%Y-%m-%d %H:%M:%S"),
        "scanned_stocks": len(scanned),
        "pairs": pairs,
    }
    OUTPUT_FILE.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    return pairs


def main() -> None:
    parser = argparse.ArgumentParser(description="Discover stock-specific high-win-rate broker pairs in batches.")
    parser.add_argument("--batch", type=int, default=15, help="How many new stocks to scan in this run.")
    parser.add_argument("--min-val", type=float, default=50_000_000, help="Min daily trade value (TWD).")
    parser.add_argument("--max-val", type=float, default=2_000_000_000, help="Max daily trade value (TWD).")
    parser.add_argument("--sleep", type=float, default=1.0, help="Pause seconds between stocks.")
    args = parser.parse_args()

    prog = _load_progress()
    universe = _build_universe(args.min_val, args.max_val)
    pending = [s for s in universe if s["code"] not in prog["scanned"]]
    todo = pending[: args.batch]
    print(f"中型股母體 {len(universe)} 檔 | 已掃 {len(prog['scanned'])} 檔 | 本次將掃 {len(todo)} 檔", flush=True)

    for idx, stock in enumerate(todo, 1):
        code = stock["code"]
        t0 = time.time()
        try:
            rep = build_broker_report(code, broker_limit=20, top_days=365)
            prog["scanned"][code] = {
                "name": stock["name"],
                "sector": stock["sector"],
                "scanned_at": datetime.now(TW_TZ).strftime("%Y-%m-%d"),
                "brokers": rep["brokers"],
            }
            _save_progress(prog)
            print(f"  [{idx}/{len(todo)}] {code} {stock['name']} 完成 ({len(rep['brokers'])}家, {time.time()-t0:.1f}s)", flush=True)
        except Exception as exc:
            print(f"  [{idx}/{len(todo)}] {code} {stock['name']} 略過: {exc}", flush=True)
        if idx < len(todo):
            time.sleep(args.sleep)

    pairs = _export_special_pairs(prog)
    print(f"\n已輸出 {len(pairs)} 組黃金配對到 {OUTPUT_FILE}（累計已掃 {len(prog['scanned'])} 檔）", flush=True)
    for p in pairs[:10]:
        print(
            f"  {p['code']} {p['name']} | {p['broker']} | 大買3日:{p['big_exwin3']}% (>={p['big_thresh3']}張) "
            f"加權:{p['big_exwavg3']}% 續漲:{p['cont_given3']}% 專屬:{p['specificity']}pp",
            flush=True,
        )


if __name__ == "__main__":
    main()
