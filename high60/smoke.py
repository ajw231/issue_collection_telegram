"""Integration test on the last complete session, without secrets."""
from datetime import datetime, timezone, timedelta
from .market import baseline, collect, universe
from .screen import scan, sector_view


def smoke():
    today = datetime.now(timezone(timedelta(hours=9))).date()
    days, seed = baseline((today - timedelta(days=1)).strftime("%Y%m%d"))
    listed, src = universe()
    print("기준일", days[-1], "명부", src, len(listed))
    charts, quotes, errors = collect(listed, days, seed, False)
    highs, trend, incomplete = scan(listed, charts, days, quotes)
    sectors = sector_view(trend)
    print("수집", len(charts), "누락", errors, "이력 부족", incomplete,
          "신고가", len(highs), "업종 수", len(sectors))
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
