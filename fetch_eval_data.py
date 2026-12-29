"""Download and cache the public history used by eval_edge.py."""

from __future__ import annotations

import argparse
from datetime import date, datetime

from eval_fetch import load_companies, load_themes, load_tw_panel, retry_missing_inst, yahoo_chart
from us_sectors import FINE, SECTORS


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--tw-start", default="2022-01-03")
    parser.add_argument("--tw-end", default="")
    parser.add_argument("--skip-us", action="store_true")
    args = parser.parse_args()
    end = date.fromisoformat(args.tw_end) if args.tw_end else datetime.now().date()
    panel, meta = load_tw_panel(date.fromisoformat(args.tw_start), end)
    print(meta, flush=True)
    if any(not entry.get("inst") for entry in panel):
        retry_missing_inst(panel)
    load_companies()
    try:
        load_themes()
    except Exception as exc:
        print(f"themes gap: {exc}", flush=True)
    if args.skip_us:
        return
    symbols = ["SPY", "^TWII"]
    for etf, _label, holdings in SECTORS + FINE:
        if etf not in symbols:
            symbols.append(etf)
        for symbol in holdings:
            if symbol not in symbols:
                symbols.append(symbol)
    failed = []
    for i, symbol in enumerate(symbols, 1):
        chart = yahoo_chart(symbol, "5y")
        if not chart:
            failed.append(symbol)
        if i % 20 == 0 or i == len(symbols):
            print(f"[Yahoo] {i}/{len(symbols)} failed={len(failed)}", flush=True)
    print({"yahoo_failed": failed}, flush=True)


if __name__ == "__main__":
    main()
