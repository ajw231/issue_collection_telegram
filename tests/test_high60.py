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
from high60.evidence import sources, validated
from high60.market import listed, sessions, quotes, kind_list
from high60.report import deliver, session_end, Rejected, run
from high60.render import summary, chunks, detail
from high60.screen import breakout, scan, sector, sector_view

DAYS = [(datetime(2026, 1, 1) + timedelta(days=i)).strftime("%Y%m%d") for i in range(85)]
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

    def test_safe_render_and_chunking(self):
        h = sample()[0][0]
        body = detail(1, h, ([], 2), None)
        self.assertIn("수집 실패", body)
        self.assertIn("투자 가설 보류", body)
        batches = list(chunks([(i, body) for i in range(307)]))
        self.assertEqual([k for keys, _ in batches for k in keys], list(range(307)))
        self.assertTrue(all(len(s) <= 3500 for _, s in batches))

    def test_intraday_preview_and_guard(self):
        at = datetime(2026,12,14,11)
        self.assertEqual(session_end(at, False), "20261213")
        with self.assertRaises(RuntimeError):
            session_end(at, True)

    def test_no_fallback_to_existing_bot(self):
        with patch.dict("os.environ", {"HIGH60_BOT_TOKEN":"", "TELEGRAM_BOT_TOKEN":"old"}), \
                patch("high60.report.load", return_value={"done":False}), patch("high60.report.send") as send:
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

        eod = datetime.strptime(DAYS[-1] + "1700", "%Y%m%d%H%M")
        seq = [str(x) for x in range(100000, 100075)]
        issuers = {k: dict(INFO, ticker=k, name=f"테스트 & {k}") for k in seq}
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
                (evidence, "sources", lambda *args: ([], 2)),
                (report, "OUT", Path(tmp) / "out"), (report, "STATE", Path(tmp) / "state.json"),
            ]:
                stack.enter_context(patch.object(mod, name, value))
            report.run("preview")
            self.assertFalse(sent)
            self.assertTrue((report.OUT / "preview.txt").is_file())
            self.assertFalse(report.STATE.exists())
            report.run("scheduled")
            report.run("scheduled")
            self.assertEqual(len(sent), 14)
            self.assertEqual(sum(s.count("🏢") for s in sent), 75)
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
