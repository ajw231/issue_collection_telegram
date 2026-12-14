"""Daily data from a public KRX issuer list and NAVER's daily charts."""
from __future__ import annotations

import json
import re
import time
from datetime import datetime
from urllib.error import HTTPError
from urllib.request import Request, urlopen

UNIVERSE = "https://raw.githubusercontent.com/ajw231/stock_screener_kr/main/config/market-universe.json"
KIND = "https://kind.krx.co.kr/corpgeneral/corpList.do?method=download&searchType=13"
CHART = "https://fchart.stock.naver.com/sise.nhn?symbol={}&timeframe=day&count=125&requestType=0"


def get(url, attempts=2):
    req = Request(url, headers={"User-Agent": "Mozilla/5.0 (compatible; High60/1.0)"})
    for i in range(attempts):
        try:
            with urlopen(req, timeout=10) as resp:
                return resp.read(5_000_000)
        except (OSError, ValueError) as exc:
            if i + 1 == attempts or isinstance(exc, HTTPError) and exc.code in (400, 401, 403, 404):
                raise
            time.sleep(1 + i * 2)


def parse_chart(raw):
    rows = {}
    for item in re.findall(rb'<item\s+data="([^"]+)"', raw):
        fields = item.split(b"|")
        day = fields[0].decode("ascii")
        if len(fields) < 6 or not re.fullmatch(r"\d{8}", day) or day in rows:
            raise ValueError("malformed chart")
        price, volume = map(int, fields[4:6])
        if price > 0 and volume >= 0:
            rows[day] = (price, volume)
    if not rows:
        raise ValueError("no daily bars")
    return dict(sorted(rows.items()))
