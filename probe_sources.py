"""Check whether the public market sources answer from this machine."""

from __future__ import annotations

import sys
import urllib.request

from common import USER_AGENT

SOURCES = (
    ("TWSE", "https://www.twse.com.tw/exchangeReport/MI_INDEX?response=json&date=20261229&type=ALLBUT0999"),
    ("TPEx", "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_daily_close_quotes"),
    ("MIS", "https://mis.twse.com.tw/stock/api/getStockInfo.jsp?json=1&delay=0&ex_ch=tse_2330.tw"),
)


def main() -> int:
    failed = 0
    for name, url in SOURCES:
        request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Referer": "https://mis.twse.com.tw/stock/index.jsp"})
        try:
            with urllib.request.urlopen(request, timeout=25) as response:
                body = response.read(80)
                print(f"{name} OK status={getattr(response, 'status', 200)} bytes={len(body)}")
        except Exception as exc:
            failed += 1
            print(f"{name} FAIL {exc}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
