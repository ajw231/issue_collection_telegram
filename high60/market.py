"""Daily data from a public KRX issuer list and NAVER's daily charts."""
from __future__ import annotations

import json
import re
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from html import unescape
from http.client import HTTPException
from threading import Lock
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
        except (OSError, ValueError, HTTPException) as exc:
            if i + 1 == attempts or isinstance(exc, HTTPError) and exc.code in (400, 401, 403, 404):
                if isinstance(exc, HTTPException):
                    raise OSError("incomplete HTTP response") from None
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


MARKET = "https://m.stock.naver.com/api/stocks/marketValue/{}?page={}&pageSize=100"
REFERENCE = ("005930", "000660", "035420")
_lock = Lock()
_last = 0.0


def limited_get(url):
    global _last
    with _lock:
        time.sleep(max(0.0, _last + 0.16 - time.monotonic()))
        _last = time.monotonic()
    return get(url)


def listed(companies):
    out = {}
    for c in companies:
        code, name = c["ticker"], c["name"]
        if c["market"] not in ("KOSPI", "KOSDAQ") or not re.fullmatch(r"[0-9A-Z]{6}", code):
            continue
        if re.search(r"스팩|기업인수목적|SPAC", name, re.I):
            continue
        if code in out:
            raise ValueError("중복 종목코드")
        out[code] = c
    return out


def kind_list(raw):
    body = raw.decode("cp949")
    markets = {"유가": "KOSPI", "유가증권": "KOSPI", "코스피": "KOSPI", "코스닥": "KOSDAQ"}
    firms = []
    for row in re.findall(r"<tr\b[^>]*>(.*?)</tr>", body, re.I | re.S):
        cells = [unescape(re.sub(r"<[^>]*>", "", t)).strip()
                 for t in re.findall(r"<td\b[^>]*>(.*?)</td>", row, re.I | re.S)]
        if len(cells) < 6 or cells[1] not in markets:
            continue
        name, market, code, sector, products, date = cells[:6]
        firms.append(dict(name=name, ticker=code, market=markets[market], sector=sector,
                          products=products, listedAt=date))
    return listed(firms)


def universe():
    for label, url, parse in [
        ("KIND", KIND, kind_list),
        ("기존 스크리너 명부", UNIVERSE, lambda raw: listed(json.loads(raw)["companies"])),
    ]:
        try:
            result = parse(get(url))
            counts = Counter(c["market"] for c in result.values())
            if counts["KOSPI"] >= 700 and counts["KOSDAQ"] >= 1500:
                return result, label
        except (OSError, ValueError, KeyError, TypeError):
            pass
    raise RuntimeError("상장사 명부 확인 실패")


def number(value):
    try:
        return int(str(value).replace(",", ""))
    except ValueError:
        return 0


def quotes(market, pages=60):
    result = {}
    for page in range(1, pages + 1):
        data = json.loads(limited_get(MARKET.format(market, page)))
        items = data["stocks"]
        count = len(result)
        for q in items:
            code = q["itemCode"]
            result[code] = dict(day=(q.get("localTradedAt") or "")[:10].replace("-", ""),
                                price=number(q.get("closePrice")),
                                cap=number(q.get("marketValueRaw")) or number(q.get("marketValue")) * 10**8,
                                amount=number(q.get("accumulatedTradingValueRaw")) or
                                       number(q.get("accumulatedTradingValue")) * 10**6,
                                status=q.get("marketStatus"), volume=number(q.get("accumulatedTradingVolume")),
                                stopped=isinstance(q.get("tradeStopType"), dict) and
                                        q["tradeStopType"].get("name") in {"STOP", "STOPPED", "HALTED"})
        if not items or count == len(result) or len(items) < 100 or len(result) >= (number(data.get("totalCount")) or 99999):
            break
    return result


def chart(code):
    try:
        return parse_chart(limited_get(CHART.format(code)))
    except (OSError, ValueError):
        return {}


def alternate_chart(code, start, end):
    """A second daily series when the chart cache is stale or unavailable."""
    url = (f"https://api.stock.naver.com/chart/domestic/item/{code}/day"
           f"?startDateTime={start}&endDateTime={end}")
    try:
        rows = json.loads(limited_get(url))
        series = {}
        for row in rows:
            day, close, volume = row["localDate"], row["closePrice"], row["accumulatedTradingVolume"]
            if (not re.fullmatch(r"\d{8}", day) or day in series or not start <= day <= end
                    or close <= 0 or int(close) != close or volume < 0 or int(volume) != volume):
                return {}
            series[day] = (int(close), int(volume))
        return dict(sorted(series.items()))
    except (OSError, ValueError, TypeError, KeyError, OverflowError):
        return {}


def sessions(charts, end):
    common = Counter(d for bars in charts for d, (_, volume) in bars.items() if d <= end and volume)
    days = sorted(d for d, count in common.items() if count >= 2)
    if len(days) < 80:
        raise RuntimeError("기준 거래일 확인 실패")
    return days


def baseline(end):
    charts = {k: chart(k) for k in REFERENCE}
    return sessions(charts.values(), end), charts


def collect(companies, days, charts, live):
    raw_quotes = {}
    for market in ("KOSPI", "KOSDAQ"):
        raw_quotes.update(quotes(market))
    date = days[-1]
    listed_codes = {k for k, c in companies.items()
                    if (c.get("listedAt") or "").replace("-", "") <= days[-61]}
    if live:
        # A stale row cannot be fixed by fetching candles alone. Recheck its
        # market list while retaining every quote that already matches the date.
        for market in ("KOSPI", "KOSDAQ"):
            missing = {k for k in listed_codes if companies[k]["market"] == market
                       and raw_quotes.get(k, {}).get("day") != date
                       and not raw_quotes.get(k, {}).get("stopped")}
            if missing:
                try:
                    fresh = quotes(market)
                except (OSError, ValueError, KeyError, TypeError):
                    continue
                raw_quotes.update({k: fresh[k] for k in missing if k in fresh and fresh[k]["day"] == date})
    if len(raw_quotes.keys() & listed_codes) < 0.97 * len(listed_codes):
        raise RuntimeError("시세 목록이 불완전하여 재수집 필요")
    if live:
        listed_codes = {k for k in listed_codes if not (
            raw_quotes.get(k, {}).get("stopped") and raw_quotes[k]["day"] < date)}
    current = {k: q for k, q in raw_quotes.items() if q["day"] == date and k in listed_codes}
    statuses = Counter(q["status"] for q in current.values())
    print("기준일", date, "상장", len(listed_codes), "동일 날짜", len(current),
          "시장 표시", dict(statuses), flush=True)
    if live and len(current) < 0.93 * len(listed_codes):
        raise RuntimeError("기준일과 동일한 시세가 93% 미만")
    # Some list rows show OPEN during the NXT session. The daily bar, date
    # and independently quoted closing price must agree, regardless of that flag.
    target = {k for k in listed_codes if not live or k not in current or current[k]["volume"] > 0}
    if live and sum(q["volume"] > 0 for q in current.values()) < 0.9 * len(listed_codes):
        raise RuntimeError("기준일 거래량 확인 실패")

    def valid(k):
        bar = charts.get(k, {}).get(date)
        if not bar:
            return False
        if not live:
            return True
        q = current.get(k)
        return bool(q and q["price"] == bar[0] and q["volume"] > 0 and bar[1] > 0)

    def refresh(k):
        return alternate_chart(k, days[0], date)

    with ThreadPoolExecutor(max_workers=6) as pool:
        for attempt in range(2):
            pending = sorted(k for k in target if (not live or k in current) and not valid(k))
            if not pending:
                break
            if attempt:
                print("일봉 재확인", len(pending), "기준일 없음",
                      sum(date not in charts.get(k, {}) for k in pending), "가격 불일치",
                      sum(k in current and date in charts.get(k, {}) and
                          charts[k][date][0] != current[k]["price"] for k in pending), flush=True)
                time.sleep(5)
            fetch = refresh if attempt else chart
            for i, (k, bars) in enumerate(zip(pending, pool.map(fetch, pending)), 1):
                charts[k] = bars
                if i % 500 == 0:
                    print(f"일봉 조회 {i}/{len(pending)}", flush=True)
    good = {k: charts[k] for k in target if valid(k)}
    for market in ("KOSPI", "KOSDAQ"):
        codes = {k for k in target if companies[k]["market"] == market}
        covered = len(good.keys() & codes)
        print(market, "종가 검증", covered, "/", len(codes), "시세 불일치",
              sum(k in current and charts.get(k, {}).get(date, (None,))[0] != current[k]["price"]
                  for k in codes))
        if codes and covered < 0.97 * len(codes):
            raise RuntimeError(f"{market} 일봉 검증률 97% 미만")
    if not target or len(good) < 0.97 * len(target):
        raise RuntimeError(f"일봉 부족 {len(good)}/{len(target)}. 불완전한 순위 발송 보류")
    return good, current, len(target) - len(good)
