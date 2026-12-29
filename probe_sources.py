"""Check whether the public market sources answer from this machine."""

from __future__ import annotations

import sys
import time
import urllib.request

from common import USER_AGENT

SOURCES = (
    ("TWSE", "https://www.twse.com.tw/exchangeReport/MI_INDEX?response=json&date=20261229&type=ALLBUT0999"),
    ("TPEx", "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_daily_close_quotes"),
    ("TPEx-institutions", "https://www.tpex.org.tw/web/stock/3insti/daily_trade/3itrade_hedge_result.php?l=zh-tw&o=json&se=EW&t=D&d=115/12/29"),
    ("MIS", "https://mis.twse.com.tw/stock/api/getStockInfo.jsp?json=1&delay=0&ex_ch=tse_2330.tw"),
)


def probe(name: str, url: str) -> bool:
    last_error = ""
    for attempt in range(1, 4):
        request = urllib.request.Request(
            url,
            headers={"User-Agent": USER_AGENT, "Referer": "https://mis.twse.com.tw/stock/index.jsp"},
        )
        try:
            with urllib.request.urlopen(request, timeout=25) as response:
                body = response.read(80)
                print(f"{name} OK attempt={attempt} status={getattr(response, 'status', 200)} bytes={len(body)}")
                return True
        except Exception as exc:
            last_error = str(exc)
            print(f"{name} FAIL attempt={attempt} {exc}")
            if attempt < 3:
                time.sleep(2)
    print(f"{name} unreachable after 3 attempts: {last_error}")
    return False


def main() -> int:
    failed = [name for name, url in SOURCES if not probe(name, url)]
    if failed:
        print("blocked or unreachable: " + ", ".join(failed))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
