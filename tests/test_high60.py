import unittest
from high60.market import parse_chart


class PriceTests(unittest.TestCase):
    def test_close_not_high(self):
        self.assertEqual(parse_chart(b'<item data="20261210|100|160|80|110|250|0.15" />'),
                         {"20261210": (110, 250)})

    def test_reject_invalid_chart(self):
        for data in (b"", b"<html>unavailable", b'<item data="20261211|3" />'):
            with self.assertRaises(ValueError):
                parse_chart(data)

from collections import Counter
from datetime import datetime, timedelta
import json
from unittest.mock import patch
from high60.evidence import sources, validated, matching
from high60.market import listed, sessions, quotes, kind_list
from high60.report import deliver, session_end, Rejected, run
from high60.render import summary, detail
from high60.screen import breakout, scan, sector, sector_view, pick, previous_week
from high60.profile import Profile, profile_for, company_summary
from high60.report import friday_window, valid_week
from dataclasses import replace
from high60.evidence import Analysis

DAYS = [(datetime(2026, 1, 2) + timedelta(days=i)).strftime("%Y%m%d") for i in range(85)]
INFO = {"ticker": "298040", "name": "효성중공업", "sector": "전기", "market": "KOSPI", "products": "변압기"}


def bars(last):
    return dict(zip(DAYS, [(100, 300)] * (len(DAYS) - len(last)) + [(x, 300) for x in last]))


def sample():
    return scan({"298040": INFO}, {"298040": bars([101, 102])}, DAYS, {})


class ScreenTests(unittest.TestCase):
    def test_breakout_rolling_exactly_60(self):
        data = bars([101])
        data[DAYS[-62]] = (200, 20)
        self.assertTrue(breakout(data, DAYS)[-1])
        data[DAYS[-61]] = (101, 20)
        self.assertFalse(breakout(data, DAYS)[-1])
        data[DAYS[-61]] = (103, 20)
        self.assertFalse(breakout(data, DAYS)[-1])

    def test_insufficient_history_and_no_trade(self):
        data = bars([101])
        data.pop(DAYS[-61])
        self.assertIsNone(breakout(data, DAYS)[-1])
        data = bars([101])
        data[DAYS[-1]] = (101, 0)
        self.assertFalse(breakout(data, DAYS)[-1])

    def test_rates_and_streak(self):
        highs, trend, _ = sample()
        h = highs[0]
        self.assertEqual((h.streak, h.hits, h.peak), (2, 2, 101))
        self.assertEqual(h.volume_ratio, 1)
        self.assertEqual([c["전력기기"] for c in trend], [0, 0, 0, 0, 1, 1])
        self.assertAlmostEqual(h.change, 100 / 101)

    def test_rank_order_and_invalid_quote(self):
        codes = ["005930", "000660", "298040"]
        firms = {k: dict(INFO, ticker=k) for k in codes}
        charts = {k: bars(p) for k, p in zip(codes, [[101, 102], [101], [103]])}
        q = {k: dict(day=DAYS[-1], price=charts[k][DAYS[-1]][0], cap=10, amount=a)
             for k, a in zip(codes, [1000, 300, 200])}
        q["298040"]["day"] = DAYS[-2]
        found, _, _ = scan(firms, charts, DAYS, q)
        self.assertEqual([h.code for h in found], ["000660", "298040", "005930"])
        self.assertEqual(found[1].cap, 0)

    def test_entities(self):
        issuers = [INFO, dict(INFO, ticker="0000A0", name="예시스팩1호"),
                   dict(INFO, ticker="0039K0", name="기업A"),
                   dict(INFO, ticker="003910", name="코넥스사", market="KONEX")]
        self.assertEqual(set(listed(issuers)), {"298040", "0039K0"})
        self.assertEqual(sector(dict(INFO, ticker="257720")), "화장품")
        self.assertEqual(sector(dict(INFO, ticker="005930")), "반도체")
        self.assertEqual(sector(dict(INFO, ticker="222800")), "기판·PCB")

    def test_calendar_ignores_outlier_and_future(self):
        today = bars([101])
        short = dict(list(today.items())[:-1])
        self.assertEqual(sessions([today, short, short], DAYS[-1])[-1], DAYS[-2])
        self.assertEqual(sessions([today, today], DAYS[-4])[-1], DAYS[-4])

    def test_market_summary(self):
        row = dict(itemCode="005930", localTradedAt="2026-12-11T15:30:00+09:00",
                   closePrice="20,000", accumulatedTradingValue="142", marketValueRaw="750000000",
                   accumulatedTradingVolume="7,100")
        with patch("high60.market.limited_get", return_value=json.dumps({"stocks": [row]})):
            q = quotes("KOSPI")["005930"]
        self.assertEqual((q["day"], q["cap"], q["amount"], q["volume"]),
                         ("20261211", 750000000, 142000000, 7100))

    def test_kind(self):
        text = "<tr>" + "".join(f"<td>{s}</td>" for s in ["효성중공업","유가","298040","기계","-","2018-07-13"]) + "</tr>"
        self.assertIn("298040", kind_list(text.encode("cp949")))


class SectorTests(unittest.TestCase):
    def test_rotation(self):
        trend = [Counter({"반도체":8, "조선":6, "화장품":4, "전력기기":2})] * 5
        trend.append(Counter({"전력기기":10, "반도체":7, "조선":5, "화장품":3}))
        by = {r["group"]: r for r in sector_view(trend)}
        self.assertEqual(by["전력기기"]["signal"], "진입")
        self.assertEqual(by["화장품"]["signal"], "이탈")
        self.assertEqual(by["전력기기"]["mean"], 2)
        self.assertEqual(by["전력기기"]["delta"], 30)
        self.assertIn("반도체 → 전력기기", summary("20261211", [sample()[0][0]]*25, trend, "검증"))

    def test_broad_rally(self):
        trend = [Counter(A=3, B=7)] * 5 + [Counter(A=6, B=14)]
        self.assertEqual(sector_view(trend)[1]["delta"], 0)

    def test_joint_third_and_single_issuer(self):
        trend = [Counter()] * 5 + [Counter(A=8, B=4, C=2, D=2, E=1)]
        self.assertEqual([r["group"] for r in sector_view(trend) if r["leader"]], list("ABCD"))
        self.assertFalse(sector_view([Counter()] * 5 + [Counter(X=1)])[0]["leader"])
        self.assertIn("없습니다", summary("20261210", [], [Counter()] * 6, "완료"))


class BriefTests(unittest.TestCase):
    def test_evidence_and_cutoff(self):
        def story(title, at):
            return {"title": title, "officeId": "101", "articleId": "123", "datetime": at}
        stories = [story("효성중공업 수주 계약", "202612111128"),
                   story("효성중공업 수주 계약", "202612111552"),
                   story("무관한기업 수주 계약", "202612111215")]
        with patch("high60.evidence.limited_get", side_effect=[OSError(), json.dumps([{"items": stories}])]):
            items, failures = sources("298040", "효성중공업", "20261211")
        self.assertEqual((len(items), failures), (1,1))
        self.assertEqual(items[0]["stamp"], "202612111128")

    def test_unknown_article_or_recommendation_ignored(self):
        docs = {"298040": {"기사":["신규 수주"]}}
        item = dict(code="298040", source=0, logic="수주가 매출로 전환되면 이익이 늘어날 수 있음", watch="마진")
        self.assertIn("298040", validated([item], docs))
        self.assertFalse(validated([dict(item, source=1), dict(item, code="000000"),
                                    dict(item, logic="수익률이 오를 수 있어 매수 추천")], docs))

    def test_safe_render_and_fallback(self):
        h = sample()[0][0]
        profile = Profile("전력기기", "변압기 & 전동기", "", "")
        body = detail(1, h, ([], 2), None, DAYS[-1], profile)
        self.assertIn("수집 실패", body)
        self.assertIn("판단 보류", body)
        self.assertIn("변압기 &amp; 전동기", body)
        self.assertNotIn("ticker=", body)
        self.assertLess(len(body), 3500)

    def test_intraday_preview_and_guard(self):
        at = datetime(2026,12,14,11)
        self.assertEqual(session_end(at, False), "20261213")
        with self.assertRaises(RuntimeError):
            session_end(at, True)

    def test_no_fallback_to_existing_bot(self):
        with patch.dict("os.environ", {"HIGH60_BOT_TOKEN":"", "TELEGRAM_BOT_TOKEN":"old"}), \
                patch("high60.report.now_kst", return_value=datetime(2026,12,18,18,5)), \
                patch("high60.report.load", return_value={"done":False,"pending":[]}), patch("high60.report.send") as send:
            with self.assertRaisesRegex(RuntimeError, "HIGH60_BOT_TOKEN"):
                run("scheduled")
            send.assert_not_called()

    @patch("high60.report.time.sleep")
    def test_resume_and_dedupe(self, sleep):
        state = dict(sent=[], pending=[], done=False)
        calls = []
        messages = [(["summary"], "요약"), (["A"], "에이")]
        def reject(s):
            if s == "에이":
                raise Rejected()
            calls.append(s)
        with self.assertRaises(Rejected):
            deliver(messages, state, reject, lambda x: None)
        for _ in range(2):
            deliver(messages, state, calls.append, lambda x: None)
        self.assertEqual(calls, ["요약", "에이"])

    def test_uncertain_delivery_pauses_retry(self):
        state = dict(sent=[], pending=[], done=False)
        with self.assertRaises(TimeoutError):
            deliver([(["A"], "body")], state, lambda x: (_ for _ in ()).throw(TimeoutError()), lambda x: None)
        self.assertEqual(state["pending"], ["A"])
        with self.assertRaises(RuntimeError):
            deliver([(["A"], "body")], state, lambda x: None, lambda x: None)


class PipelineTests(unittest.TestCase):
    def test_preview_then_two_runs(self):
        from contextlib import ExitStack
        from html.parser import HTMLParser
        from pathlib import Path
        import os
        from tempfile import TemporaryDirectory
        from high60 import report, market, evidence

        class Validate(HTMLParser):
            def __init__(self):
                super().__init__()
                self.nodes = []

            def handle_starttag(self, tag, attrs):
                self.nodes.append(tag)

            def handle_endtag(self, tag):
                if self.nodes.pop() != tag:
                    raise AssertionError("invalid HTML")

        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

            def read(self):
                return b'{"ok":true}'

        sent = []

        def fake(req, timeout):
            body = json.loads(req.data)["text"]
            parser = Validate()
            parser.feed(body)
            parser.close()
            self.assertLessEqual(len(body), 4096)
            self.assertFalse(parser.nodes)
            sent.append(body)
            return Response()

        eod = datetime.strptime(DAYS[-1] + "1805", "%Y%m%d%H%M")
        seq = [str(x) for x in range(100000, 100075)]
        issuers = {k: dict(INFO, ticker=k, market="KOSPI" if int(k)%2 else "KOSDAQ", name=f"테스트 & {k}") for k in seq}
        trades = {k: bars([101 + int(k) % 4, 105]) for k in seq}
        quotes_ = {k: dict(day=DAYS[-1], price=105, cap=10**11, amount=2*10**10,
                           volume=500, status="CLOSE") for k in seq}
        with TemporaryDirectory(dir=".") as tmp, ExitStack() as stack:
            stack.enter_context(patch.dict(os.environ, {"TELEGRAM_CHAT_ID":"10000",
                                "HIGH60_BOT_TOKEN":"102030:" + "x"*30, "GEMINI_API_KEY":""}))
            for mod, name, value in [
                (report, "now_kst", lambda: eod), (report, "baseline", lambda d: (DAYS, trades)),
                (report, "universe", lambda: (issuers, "KIND")), (market, "quotes", lambda _: quotes_),
                (report, "urlopen", fake), (report.time, "sleep", lambda _: None),
                (report, "verify_closes", lambda hs, day: self.assertEqual(len(hs), 10)),
                (evidence, "sources", lambda *args: ([], 2)),
                (report, "profiles", lambda highs, *_: {h.code: Profile("기계", "변압기", "", "") for h in highs}),
                (report, "OUT", Path(tmp) / "out"), (report, "STATE", Path(tmp) / "state.json"),
            ]:
                stack.enter_context(patch.object(mod, name, value))
            report.run("preview")
            self.assertFalse(sent)
            self.assertTrue((report.OUT / "preview.txt").is_file())
            self.assertFalse(report.STATE.exists())
            report.run("scheduled")
            report.run("scheduled")
            self.assertEqual(len(sent), 11)
            self.assertEqual(sum(s.count("🏢") for s in sent), 10)
            self.assertEqual(sum("코스피 " in s for s in sent[1:]), 5)
            self.assertEqual(sum("코스닥 " in s for s in sent[1:]), 5)
            self.assertIn("전체 75종목", sent[0])
            self.assertNotIn("테스트", report.STATE.read_text())
            self.assertTrue(report.load(DAYS[-1])["done"])

    def test_open_label_after_close_with_matching_prices(self):
        from high60.market import collect
        q = {"298040": {"day": DAYS[-1], "status": "OPEN", "price": 110, "volume": 500}}
        with patch("high60.market.quotes", return_value=q):
            good, _, errors = collect({"298040": INFO}, DAYS, {"298040": bars([110])}, True)
            self.assertEqual((len(good), errors), (1, 0))

    def test_session_without_prices(self):
        from high60.market import collect
        q = {"298040": {"day": DAYS[-1], "status": "CLOSE", "price": 110, "volume": 0}}
        with patch("high60.market.quotes", return_value=q), self.assertRaises(RuntimeError):
            collect({"298040": INFO}, DAYS, {"298040": bars([110])}, True)


class WeeklyTests(unittest.TestCase):
    def test_time_gate_and_holiday_week(self):
        self.assertFalse(friday_window(datetime(2026, 12, 24, 19)))
        self.assertFalse(friday_window(datetime(2026, 12, 25, 17, 59)))
        self.assertTrue(friday_window(datetime(2026, 12, 25, 18)))
        self.assertTrue(friday_window(datetime(2026, 12, 25, 20, 17)))
        self.assertFalse(friday_window(datetime(2026, 12, 26, 2, 0)))
        self.assertTrue(valid_week("20261224", datetime(2026, 12, 25, 18, 5)))
        self.assertTrue(valid_week("20261230", datetime(2027, 1, 1, 18, 5)))
        self.assertFalse(valid_week("20261218", datetime(2026, 12, 25, 18, 5)))

    def test_old_weekday_timer_cannot_send(self):
        with patch("high60.report.now_kst", return_value=datetime(2026, 12, 21, 20)), \
                patch("high60.report.baseline") as b:
            run("scheduled")
            run("send")
            b.assert_not_called()

    def test_five_per_market_turnover_first(self):
        h = sample()[0][0]
        pool = [replace(h, code=str(100000+i), market="KOSPI" if i < 8 else "KOSDAQ",
                        amount=i+1, streak=i%3+1) for i in range(10)]
        self.assertEqual([a.amount for a in pick(pool)], [8,7,6,5,4,10,9])
        self.assertEqual(pick([]), [])
        self.assertEqual([a.code for a in pick([replace(h, code="002010"), replace(h, code="001010")])],
                         ["001010","002010"])

    def test_weekly_history_with_two_holidays(self):
        days = [(datetime(2026,12,24) - timedelta(days=i)).strftime("%Y%m%d") for i in range(140)]
        days = sorted(d for d in days if datetime.strptime(d,"%Y%m%d").weekday() < 5 and d!="20261218")
        data = {d: (100 if d!="20261217" else 102, 100) for d in days}
        self.assertEqual(previous_week({"298040":INFO}, {"298040":data}, days),
                         ("20261217",Counter({"전력기기":1})))

    def test_profile_and_escaped_direct_link(self):
        h = replace(sample()[0][0], code="000660", name="SK하이닉스", group="반도체",
                    close=1350000, cap=10**15, peak=1300000)
        snap = {"company":{"ticker":"000660","market":"KOSPI"},
                "profile":{"businesses":[{"description":"HBM, 서버 DDR5, 기업용 SSD"}]}}
        p = profile_for(h, {"sector":"반도체 제조업","products":"반도체"}, snap, "", "20261218")
        self.assertIn("반도체 · 메모리", p.industry)
        self.assertIn("클라우드", p.buyers)
        facts = [{"event":True,"title":"수주 계약 & 신규 공급", "label":"공시", "day":"12/18",
                  "url":"https://example.org/a?b=1&c=2"}]
        body = detail(3,h,(facts,0),Analysis(0,"출하가 늘면 매출 증가 가능","출하량"),"20261218",p)
        for token in ["12.18 15:30", "💵 Price", "1,350,000원","1,000조원", "주요 제품",
                      "투자 가설", "수요처(추정)", "주가 상승 논리", "ticker=000660&amp;view=dashboard",
                      "공시 12/18", "수주 계약 &amp; 신규 공급", "확인 지표", "🔗 스냅샷"]:
            self.assertIn(token, body)
        self.assertEqual(body.count("━━━━━━━━━━━━━━"),4)
        self.assertFalse(profile_for(h,INFO,{"company":{"ticker":"000020","market":"KOSPI"}},"","20261218").url)

    def test_memory_equipment_is_not_a_memory_vendor(self):
        h = replace(sample()[0][0], group="반도체")
        p = profile_for(h, {"sector":"반도체 제조용 기계 제조업","products":"HBM 검사 장비"}, {}, "", "20261218")
        self.assertNotIn("메모리", p.industry)
        self.assertIn("패키징", p.buyers)

    def test_grounded_extraction_only(self):
        rows = [{"code":"000660","products":["HBM","다른제품"],"customers":"근거없는 고객사", "source":72}]
        docs = {"000660":{"사업":"HBM 메모리", "기사":[],"기업자료":"주요 고객은 서버 업체"}}
        a = validated(rows, docs)["000660"]
        self.assertEqual(a.products, ("HBM",))
        self.assertFalse(a.customers)
        self.assertIsNone(a.source)
        rows[0]["customers"] = "주요 고객은 서버 업체"
        self.assertEqual(validated(rows, docs)["000660"].customers, "주요 고객은 서버 업체")

    def test_company_overview_parser(self):
        page = '<ul id="cmp_comment"><li>주요 제품은 <b>메모리</b>입니다.</li></ul><li>광고</li>'
        self.assertEqual(company_summary(page.encode()), "주요 제품은 메모리입니다.")

    def test_after_close_and_wrong_company_cannot_be_used(self):
        raw = [{"items": [{"title":"효성중공업 공급계약", "datetime":"202612181532",
                           "officeId":"123","articleId":"001"}]}]
        with patch("high60.evidence.limited_get", side_effect=[json.dumps({"result":[]}), json.dumps(raw)]), \
                patch("high60.evidence.supplemental_news", return_value=[]):
            self.assertEqual(sources("298040","효성중공업","20261218"), ([],0))

    def test_mismatched_quote_excluded(self):
        from high60.market import collect
        pool = {str(100000+i): dict(INFO, ticker=str(100000+i)) for i in range(50)}
        series = {k:bars([110]) for k in pool}
        q = {k:dict(day=DAYS[-1],status="OPEN",price=110,volume=500) for k in pool}
        q["100001"]["previous"] = 115
        with patch("high60.market.quotes", return_value=q), patch("high60.market.time.sleep"), \
                patch("high60.market.regular_series", return_value=bars([110])):
            good, _, missing = collect(pool, DAYS, series, True)
        self.assertNotIn("100001", good)
        self.assertEqual(missing, 1)

    def test_similar_issuer_is_excluded(self):
        self.assertFalse(matching("현대차", "현대차증권, 실적 급증"))
        self.assertFalse(matching("삼성전자", "삼성전자우 신고가"))
        self.assertFalse(matching("효성", "효성중공업, 미국서 수주"))
        self.assertTrue(matching("SK하이닉스", "SK 하이닉스의 DDR5 출하 확대"))

    def test_incomplete_profile_connection_is_optional(self):
        from high60.market import get
        from http.client import IncompleteRead
        with patch("high60.market.urlopen", side_effect=IncompleteRead(b"partial")):
            with self.assertRaises(OSError):
                get("https://example.org/data", attempts=1)

    def test_missing_turnover_prevents_wrong_ranking(self):
        import os
        fake_time = datetime.strptime(DAYS[-1] + "1805", "%Y%m%d%H%M")
        with patch.dict(os.environ, {"HIGH60_BOT_TOKEN":"102030:"+"x"*30, "TELEGRAM_CHAT_ID":"111"}), \
                patch("high60.report.now_kst", return_value=fake_time), \
                patch("high60.report.load", return_value={"done":False, "sent":[], "pending":[]}), \
                patch("high60.report.baseline", return_value=(DAYS, {})), \
                patch("high60.report.universe", return_value=({"298040":INFO},"KIND")), \
                patch("high60.report.collect", return_value=({"298040":bars([110])},{},0)), \
                self.assertRaisesRegex(RuntimeError, "거래대금"):
            run("scheduled")

    def test_market_list_refreshed_for_stale_dates(self):
        from high60.market import collect
        row = dict(day=DAYS[-1], status="OPEN", price=110, volume=500)
        stale = {"298040":dict(row, day=DAYS[-2])}
        with patch("high60.market.quotes", side_effect=[stale, {}, {"298040":row}]) as get:
            good, _, errors = collect({"298040":INFO}, DAYS, {"298040":bars([110])}, True)
        self.assertEqual(get.call_count, 3)
        self.assertEqual((len(good), errors), (1, 0))

    def test_after_market_price_does_not_change_the_regular_close(self):
        from high60.market import collect
        q = {"298040":dict(day=DAYS[-1], status="OPEN", price=112, cap=112000, volume=500, previous=100)}
        with patch("high60.market.quotes", return_value=q), patch("high60.market.time.sleep"), \
                patch("high60.market.regular_series", side_effect=[{}, bars([110])]) as get:
            good, closing, missing = collect({"298040":INFO}, DAYS, {}, True)
        self.assertEqual(get.call_count, 2)
        self.assertEqual(good["298040"][DAYS[-1]][0], 110)
        self.assertEqual((closing["298040"]["price"], closing["298040"]["cap"]), (110,110000))
        self.assertEqual(missing, 0)

    def test_closing_auction_not_after_hours(self):
        from high60.market import parse_regular_minutes
        def price(hm, v, qty=1):
            return dict(localDateTime=DAYS[-1]+hm+"00",currentPrice=v, accumulatedTradingVolume=qty)
        rows = [price("0900",87),price("1519",99),price("1530",100),price("1540",111),price("1959",120)]
        self.assertEqual(parse_regular_minutes(rows, DAYS[-1]), 100)
        self.assertEqual(parse_regular_minutes([price("1430",91),price("1530",90,0)], DAYS[-1]),91)
        self.assertIsNone(parse_regular_minutes(rows,DAYS[-2]))

    def test_regular_history_recovered_from_next_session_signed_difference(self):
        from high60.market import history
        days = ["20261217","20261218","20261221"]
        rows = [dict(localTradedAt=d, closePrice=str(p), compareToPreviousClosePrice=str(diff),
                     accumulatedTradingVolume=1000) for d,p,diff in
                [("2026-12-21",14220,-40),("2026-12-18",14340,-210),("2026-12-17",14500,610)]]
        values = history(rows,days,14240)
        self.assertEqual([values[d][0] for d in days], [14550,14260,14240])
        self.assertNotIn(days[0], history([rows[0],rows[2]],days,14240))
        with self.assertRaises(ValueError):
            history(rows + rows,days,14240)

    def test_cannot_set_a_high_with_an_after_hours_rally(self):
        from high60.market import history
        data = [dict(localTradedAt=d,closePrice=100,compareToPreviousClosePrice=0,
                     accumulatedTradingVolume=200) for d in DAYS]
        data[-1].update(closePrice=105, compareToPreviousClosePrice=5)
        projected = history(data,DAYS,99)
        self.assertFalse(breakout(projected, DAYS)[-1])
        data[-1].update(closePrice=95, compareToPreviousClosePrice=-5)
        self.assertTrue(breakout(history(data,DAYS,103), DAYS)[-1])

    def test_no_trade_and_suspended_quotes_are_not_missing_history(self):
        from high60.market import collect
        pool = {str(100000+i): dict(INFO, ticker=str(100000+i)) for i in range(30)}
        series = {k:bars([110]) for k in pool}
        q = {k:dict(day=DAYS[-1],status="OPEN",price=110,volume=500) for k in pool}
        q["100001"].update(volume=0)
        q["100002"].update(stopped=True,day=DAYS[-2])
        with patch("high60.market.quotes", return_value=q):
            good, _, missing = collect(pool, DAYS, series, True)
        self.assertEqual((len(good),missing), (28,0))

    def test_inconsistent_full_day_candle_stops_delivery(self):
        from high60.market import verify_closes
        h = sample()[0][0]
        row = dict(localDateTime=DAYS[-1]+"153000", currentPrice=h.close, accumulatedTradingVolume=50)
        with patch("high60.market.limited_get", return_value=json.dumps([row])):
            verify_closes([h], DAYS[-1])
        row.update(currentPrice=h.close+1)
        with patch("high60.market.limited_get", return_value=json.dumps([row])), self.assertRaises(RuntimeError):
            verify_closes([h], DAYS[-1])

    def test_reverse_split_is_not_a_breakout(self):
        from high60.market import history
        rows = [dict(localTradedAt=d, closePrice=(500 if d==DAYS[-1] else 100),
                     compareToPreviousClosePrice=0, accumulatedTradingVolume=10) for d in DAYS]
        data = history(rows,DAYS,500)
        self.assertIsNone(breakout(data,DAYS)[-1])
