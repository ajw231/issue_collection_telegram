"""Integration test on the last complete session, without secrets."""
from datetime import datetime, timezone, timedelta
from .market import baseline, collect, universe, quotes, REFERENCE
from .evidence import sources
from .screen import scan, sector_view, pick, MARKETS


def replay():
    now = datetime.now(timezone(timedelta(hours=9)))
    end = now if now.hour >= 16 else now - timedelta(days=1)
    days, seed = baseline(end.strftime("%Y%m%d"))
    listed, src = universe()
    print("기준일", days[-1], "명부", src, len(listed))
    charts, quotes, errors = collect(listed, days, seed, now.hour >= 16)
    highs, trend, incomplete = scan(listed, charts, days, quotes)
    sectors = sector_view(trend)
    print("수집", len(charts), "누락", errors, "이력 부족", incomplete,
          "신고가", len(highs), "업종 수", len(sectors))
    selected = pick(highs)
    for market in MARKETS:
        pool = [h for h in highs if h.market == market]
        chosen = [h for h in selected if h.market == market]
        print(market, "신고가", len(pool), "선정", len(chosen), "시총·거래대금 확인",
              sum(bool(h.cap and h.amount) for h in chosen))
        assert len(chosen) == min(len(pool), 5)
        assert [h.amount for h in chosen] == sorted((h.amount for h in pool), reverse=True)[:5]
    assert sum(trend[-1].values()) == len(highs)
    assert len(charts) > 2000
    assert len({h.code for h in highs}) == len(highs)
    assert all(h.close > h.peak and h.change > 0 for h in highs)
    for code, bars in charts.items():
        try:
            prices = [bars[d][0] for d in days[-61:]]
        except KeyError:
            continue
        assert (code in {h.code for h in highs}) == (bars[days[-1]][1] > 0 and
                                                     prices[-1] > max(prices[:-1]))


def smoke():
    now = datetime.now(timezone(timedelta(hours=9)))
    day = now.strftime("%Y%m%d")
    firms, src = universe()
    days, charts = baseline(day)
    q = quotes("KOSPI", 1)
    print("상장사", src, len(firms), "최근 일봉", days[-1])
    assert all(code in firms for code in REFERENCE)
    assert len(days) >= 85
    assert q["005930"]["price"] > 0 and q["005930"]["cap"] > 0
    docs, failed = sources("005930", firms["005930"]["name"], days[-1])
    print("뉴스·공시 표본", len(docs), "실패 출처", failed)
    assert failed < 2
    assert any(bars.get(days[-1]) for bars in charts.values())
    from .market import get, MARKET, chart, alternate_chart
    from collections import defaultdict
    import re,json
    for code in ("389260","005930","000660","035420","257720"):
        day = days[-1]
        series=chart(code)
        raw=get("https://fchart.stock.naver.com/sise.nhn?symbol="+code+"&timeframe=minute&count=600&requestType=0")
        daily=defaultdict(list)
        for d,hm,cl,vol in re.findall(rb'<item data="(\d{8})(\d{4})\|[^|]*\|[^|]*\|[^|]*\|(\d+)\|(\d+)',raw):
            daily[d.decode()].append((hm.decode(),int(cl),int(vol)))
        for size in (100, 60, 30):
            try:
                prices = json.loads(get(f"https://m.stock.naver.com/api/stock/{code}/price?pageSize={size}&page=1"))
                break
            except OSError:
                continue
        prices = {p['localTradedAt'].replace("-",""): (int(p["closePrice"].replace(",","")), int(p["compareToPreviousClosePrice"].replace(",",""))) for p in prices}
        print("과거 시세",code,len(prices),sum(1 for i,d in enumerate(days) if i>0 and d in prices and d in series and days[i-1] in series and prices[d][0]-prices[d][1]!=series[days[i-1]][0]))
        for d in sorted(daily)[-4:]:
            reg=[v for v in daily[d] if v[0]<="1530"]
            print("종가 비교",code,d,reg[-1:] or None,daily[d][-1],series.get(d),prices.get(d))
        if code in ("389260","005930"):
            inf=json.loads(get(f"https://m.stock.naver.com/api/stock/{code}/integration"))
            print("종가 필드",code,[(k.get("code"),k.get("key"),k.get("value")) for k in inf.get("totalInfos",[])][:26])
            for stamp in ("1500","0900"):
                arr=json.loads(get(f"https://api.stock.naver.com/chart/domestic/item/{code}/minute?startDateTime={day}{stamp}&endDateTime={day}1530"))
                print("정규장 분봉",code,stamp,len(arr),str(arr[-1:]),sum(a["accumulatedTradingVolume"] for a in arr))
    profile_check(days[-1], firms)

def profile_check(day, firms):
    from types import SimpleNamespace
    from .profile import resolve
    for code in ("000660", "257720", "298040"):
        firm = firms[code]
        h = SimpleNamespace(code=code, group=firm["sector"], market=firm["market"])
        p = resolve(h, firm, day)
        print("스냅샷 점검", code, bool(p.url), "기업 자료", len(p.notes), bool(p.source))
        if not p.url:
            print("스크리너 종목 페이지 확인 불가", code)


if __name__ == "__main__":
    replay()
