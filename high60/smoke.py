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
    import json
    from .market import get
    for code in ("000660","389260","298040","257720","005930"):
        series={}
        for page in [1,2]:
            arr=json.loads(get(f"https://m.stock.naver.com/api/stock/{code}/price?pageSize=60&page={page}"))
            print("페이지",code,page,len(arr),arr[0]["localTradedAt"],arr[-1]["localTradedAt"])
            for row in arr:
                k=row["localTradedAt"].replace("-","")
                series[k]=int(row["closePrice"].replace(",",""))-int(row["compareToPreviousClosePrice"].replace(",",""))
        if code in ("000660","389260"):
            for i in (-1,-2,-6,-11,-30,-59,-61):
                day=days[i]
                data=json.loads(get(f"https://api.stock.naver.com/chart/domestic/item/{code}/minute?startDateTime={day}1500&endDateTime={day}1530"))
                print("일자 확인",code,day,len(data),data[-1]["currentPrice"] if data else "",series.get(days[i+1]) if i<-1 else "당일")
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
