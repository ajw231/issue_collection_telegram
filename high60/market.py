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
_locks = (Lock(), Lock())
_last = [0.0, 0.0]


def limited_get(url):
    host = int(url.startswith("https://api.stock.naver.com/"))
    with _locks[host]:
        time.sleep(max(0.0, _last[host] + 0.16 - time.monotonic()))
        _last[host] = time.monotonic()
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
            reference = None
            if q.get("compareToPreviousClosePrice") is not None:
                reference = number(q["closePrice"]) - number(q["compareToPreviousClosePrice"])
            result[code] = dict(previous=reference, day=(q.get("localTradedAt") or "")[:10].replace("-", ""),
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


HISTORY = "https://m.stock.naver.com/api/stock/{}/price?pageSize=60&page={}"
MINUTES = ("https://api.stock.naver.com/chart/domestic/item/{}/minute"
           "?startDateTime={}{}&endDateTime={}1530")


def parse_regular_minutes(rows, date):
    """Use the final trade of the regular session, including the closing auction."""
    latest, price = "", None
    for row in rows:
        stamp = row["localDateTime"]
        if not re.fullmatch(r"\d{14}", stamp) or not date + "090000" <= stamp <= date + "153059":
            continue
        value = row["currentPrice"]
        if (stamp > latest and row["accumulatedTradingVolume"] > 0
                and value > 0 and int(value) == value):
            latest, price = stamp, int(value)
    return price


def regular_close(code, date):
    # Most stocks have a closing print. Thinly traded names may need the full day.
    for start in ("1500", "0900"):
        rows = json.loads(limited_get(MINUTES.format(code, date, start, date)))
        close = parse_regular_minutes(rows, date)
        if close:
            return close
    return None


def verify_closes(selected, date):
    """Before delivery compare shortlisted results with a new full-session request."""
    def matches(h):
        try:
            data = json.loads(limited_get(MINUTES.format(h.code, date, "0900", date)))
            return parse_regular_minutes(data, date) == h.close
        except (OSError, TypeError, KeyError, ValueError, OverflowError):
            return False

    with ThreadPoolExecutor(max_workers=4) as pool:
        if not all(pool.map(matches, selected)):
            raise RuntimeError("선정 종목의 정규장 종가 재확인 필요")


def history(rows, days, close):
    """closePrice itself can be an after-market trade. Its signed change
    uses the preceding session's regular reference, including price resets."""
    values = {}
    for row in rows:
        d = row["localTradedAt"].replace("-", "")
        if d in values or not re.fullmatch(r"\d{8}", d):
            raise ValueError("invalid daily price key")
        price = int(str(row["closePrice"]).replace(",", ""))
        change = int(str(row["compareToPreviousClosePrice"]).replace(",", ""))
        volume = int(str(row["accumulatedTradingVolume"]).replace(",", ""))
        if price <= 0 or price - change <= 0 or volume < 0:
            raise ValueError("invalid daily price")
        values[d] = (price - change, volume, price)
    result = {}
    for d, next_day in zip(days, days[1:]):
        if d in values and next_day in values:
            regular = values[next_day][0]
            reference, volume, traded = values[d]
            # A large reference reset (e.g. a reverse split) must not turn
            # a change of share units into a high. Leave a gap in the window.
            if abs(regular - reference) > reference * 0.35 and abs(regular - traded) > traded * 0.35:
                continue
            result[d] = (regular, volume)
    if close and days[-1] in values:
        result[days[-1]] = (close, values[days[-1]][1])
    return result


def regular_series(code, days):
    try:
        rows = json.loads(limited_get(HISTORY.format(code, 1)))
        if not rows:
            return {}
        if len(rows) == 60:
            rows.extend(json.loads(limited_get(HISTORY.format(code, 2))))
        close = regular_close(code, days[-1])
        return history(rows, days, close)
    except (OSError, TypeError, ValueError, KeyError, IndexError, AttributeError, OverflowError):
        return {}


def at_close(q, price):
    # The raw cap uses the last trade. Revalue its share count at the KRX close.
    observed = q["price"]
    cap = round(q.get("cap", 0) * price / observed) if observed > 0 else 0
    return dict(q, price=price, cap=cap)


def sessions(charts, end):
    common = Counter(d for bars in charts for d, (_, volume) in bars.items() if d <= end and volume)
    days = sorted(d for d, count in common.items() if count >= 2)
    if len(days) < 80:
        raise RuntimeError("기준 거래일 확인 실패")
    return days


def baseline(end):
    charts = {k: chart(k) for k in REFERENCE}
    # Unadjusted last trades must not leak from the calendar into the screen.
    return sessions(charts.values(), end), {}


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
    # OPEN and the last traded price can both change until 20:00.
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
        if not (q and q["price"] > 0 and q["volume"] > 0 and bar[1] > 0):
            return False
        prev = charts[k].get(days[-2])
        return not q.get("previous") or bool(prev and prev[0] == q["previous"])

    def fetch(k):
        return regular_series(k, days)

    with ThreadPoolExecutor(max_workers=12) as pool:
        for attempt in range(2):
            pending = sorted(k for k in target if (not live or k in current) and not valid(k))
            if not pending:
                break
            if attempt:
                print("정규장 종가 재확인", len(pending), "기준일 없음",
                      sum(date not in charts.get(k, {}) for k in pending), flush=True)
                if len(pending) > 0.15 * len(target) and len(target) > 50:
                    raise RuntimeError("정규장 종가 대량 누락. 데이터 상태 재확인 필요")
                time.sleep(5)
            for i, (k, bars) in enumerate(zip(pending, pool.map(fetch, pending)), 1):
                charts[k] = bars
                if i % 500 == 0:
                    print(f"일봉 조회 {i}/{len(pending)}", flush=True)
    good = {k: charts[k] for k in target if valid(k)}
    for market in ("KOSPI", "KOSDAQ"):
        codes = {k for k in target if companies[k]["market"] == market}
        covered = len(good.keys() & codes)
        print(market, "종가 검증", covered, "/", len(codes), "시간외 가격과 다른 종목",
              sum(k in current and k in good and good[k][date][0] != current[k]["price"] for k in codes))
        if codes and covered < 0.97 * len(codes):
            raise RuntimeError(f"{market} 일봉 검증률 97% 미만")
    if not target or len(good) < 0.97 * len(target):
        raise RuntimeError(f"일봉 부족 {len(good)}/{len(target)}. 불완전한 순위 발송 보류")
    closing = {k: at_close(current[k], bars[date][0]) for k, bars in good.items() if k in current}
    return good, closing, len(target) - len(good)
