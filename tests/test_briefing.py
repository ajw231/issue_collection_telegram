import copy
from datetime import datetime
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from briefing.core import (Article, KST, article_text, canonical_url, choose_candidates, digest,
                           domain_allowed, feed_entries, origin_for, parse_date, relevant_sectors,
                           render_messages, validate_issues, window_for)
from briefing.__main__ import Journal, build, send_once
from briefing.services import DeliveryUncertain, Gemini, Http, ServiceError, Telegram, collect

ROOT = Path(__file__).resolve().parent.parent
CONFIG = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
SOURCES = json.loads((ROOT / "sources.json").read_text(encoding="utf-8"))
TEST_TEMP = ROOT / ".local-state"
TEST_TEMP.mkdir(exist_ok=True)


def article(identifier="a", source="one", scope="body", kind="media"):
    return Article(identifier, source, source, "해외", kind, "Example AI capital spending announcement",
                   f"https://example.com/{identifier}", "2026-12-04T10:00:00+09:00",
                   "The company announced capital spending of 10 billion dollars for next year. This is a plan, not expenditure already made.",
                   scope, ["ai"], source)


def issue(ids=("a",)):
    return {"issues": [{"title_ko": "기업, 내년 투자 계획 발표", "summary_ko": ["기업이 내년 투자 계획을 발표했다."],
             "importance": 4, "comparison": "same_fact" if len(ids) > 1 else "single", "evidence": [
             {"article_id": i, "quote": "The company announced capital spending of 10 billion dollars for next year.", "origin_group": "original-" + i} for i in ids]}]}


class CoreTests(unittest.TestCase):
    def test_window_boundary(self):
        start, end = window_for(datetime(2026, 12, 5, 7, 10, tzinfo=KST))
        self.assertEqual(start.isoformat(), "2026-12-04T07:00:00+09:00")
        self.assertEqual(end.isoformat(), "2026-12-05T07:00:00+09:00")
        _, before = window_for(datetime(2026, 12, 5, 6, 59, tzinfo=KST))
        self.assertEqual(before.day, 4)
        _, exact = window_for(datetime(2026, 12, 5, 7, 0, tzinfo=KST))
        self.assertEqual(exact.day, 5)

    def test_calendar_mode(self):
        start, end = window_for(datetime(2026, 12, 5, 7, 30, tzinfo=KST), "previous_calendar_day")
        self.assertEqual((start.day, start.hour, end.day, end.hour), (4, 0, 5, 0))

    def test_unknown_timezone_excluded(self):
        self.assertIsNone(parse_date("2026-12-05T06:00:00"))
        self.assertEqual(parse_date("2026-12-04T22:00:00Z").day, 5)

    def test_rss_and_atom(self):
        rss = b'<rss><channel><item><title>AI news</title><link>https://example.com/a?utm_source=x</link><pubDate>Fri, 04 Dec 2026 22:00:00 GMT</pubDate><description>Facts</description></item></channel></rss>'
        rows = feed_entries(rss)
        self.assertEqual(rows[0]["published"].hour, 7)
        self.assertEqual(rows[0]["url"], "https://example.com/a")
        atom = b'<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>News</title><link href="https://example.com/b"/><published>2026-12-04T09:00:00Z</published></entry></feed>'
        self.assertEqual(len(feed_entries(atom)), 1)

    def test_xml_entities_rejected(self):
        with self.assertRaises(ValueError):
            feed_entries(b'<!DOCTYPE x [<!ENTITY a "b">]><rss/>')

    def test_url_allowlist(self):
        self.assertFalse(domain_allowed("https://reuters.com.evil.test/", ["reuters.com"]))
        with self.assertRaises(ValueError):
            canonical_url("javascript:alert(1)")
        with self.assertRaises(ServiceError):
            Http().fetch("https://evil.test/", ["example.com"])

    def test_paywall_body_not_used(self):
        page = '<meta name="description" content="Public preview"><script type="application/ld+json">{"@type":"NewsArticle","isAccessibleForFree":false,"articleBody":"' + "Secret body " * 40 + '"}</script>'
        text, scope = article_text(page)
        self.assertEqual((text, scope), ("Public preview", "preview"))

    def test_jsonld_body(self):
        text, scope = article_text('<script type="application/ld+json">' + json.dumps({"@type": "NewsArticle", "articleBody": "Public facts. " * 40}) + '</script>')
        self.assertEqual(scope, "body")
        self.assertIn("Public facts", text)

    def test_ai_keyword_does_not_match_retail(self):
        self.assertEqual(relevant_sectors("Retail earnings", "", {"sectors": ["ai"]}, CONFIG), [])

    def test_source_balance(self):
        rows = [article(str(i), "one") for i in range(20)] + [article("foreign", "two")]
        rows[-1].region = "국내"
        chosen = choose_candidates(rows, "ai", 4)
        self.assertEqual({a.source_id for a in chosen}, {"one", "two"})

    def test_fabricated_source_or_quote_rejected(self):
        data = issue(("missing",))
        accepted, rejected = validate_issues(data, [article()], "ai", CONFIG)
        self.assertEqual((len(accepted), rejected), (0, 1))
        data = issue()
        data["issues"][0]["evidence"][0]["quote"] = "A claim that does not appear in any source"
        self.assertEqual(validate_issues(data, [article()], "ai", CONFIG)[1], 1)

    def test_headline_not_claimed_as_crosscheck(self):
        a = article(scope="headline")
        a.text = ""
        data = issue()
        data["issues"][0]["evidence"][0]["quote"] = a.title
        accepted, _ = validate_issues(data, [a], "ai", CONFIG)
        self.assertEqual(accepted[0]["label"], "제목만 확인")
        self.assertIn("본문 요약", accepted[0]["summary"][0])

    def test_same_wire_is_not_independent(self):
        a, b = article(), article("b", "two")
        a.origin = b.origin = "wire:reuters"
        b.text += " Additional details."
        accepted, _ = validate_issues(issue(("a", "b")), [a, b], "ai", CONFIG)
        self.assertNotIn("복수 출처 대조", accepted[0]["label"])

    def test_same_press_release_not_independent(self):
        a, b = article(), article("b", "two")
        b.text += " Additional details."
        data = issue(("a", "b"))
        for evidence in data["issues"][0]["evidence"]:
            evidence["origin_group"] = "same-release"
        accepted, _ = validate_issues(data, [a, b], "ai", CONFIG)
        self.assertNotIn("복수 출처 대조", accepted[0]["label"])

    def test_independent_read_sources(self):
        a, b = article(), article("b", "two")
        b.text += " Independently reported."
        accepted, _ = validate_issues(issue(("a", "b")), [a, b], "ai", CONFIG)
        self.assertEqual(accepted[0]["label"], "복수 출처 대조·자동")

    def test_official_source_label(self):
        a, b = article(), article("b", "official", kind="official")
        accepted, _ = validate_issues(issue(("a", "b")), [a, b], "ai", CONFIG)
        self.assertEqual(accepted[0]["label"], "공식 원문 대조·자동")

    def test_html_escape_and_error_vs_no_news(self):
        accepted, _ = validate_issues(issue(), [article()], "ai", CONFIG)
        accepted[0]["title"] = "제목 <script> & 내용"
        report = {"date": "2026-12-05", "window_label": "test", "coverage": [], "issues": accepted, "sector_errors": {"consumer": "failed"}}
        messages = render_messages(report, CONFIG)
        self.assertIn("&lt;script&gt;", messages[0])
        self.assertIn("뉴스가 없다는 뜻은 아닙니다", messages[-1])

    def test_core_outlet_count(self):
        for sector in CONFIG["sectors"]:
            for region in ("국내", "해외"):
                sources = [s for s in SOURCES if sector in s["sectors"] and s["region"] == region and not s.get("supplemental")]
                self.assertEqual(len(sources), 3)


class DeliveryTests(unittest.TestCase):
    def test_collection_uses_half_open_time_window(self):
        rss = '<rss><channel>' + ''.join(
            '<item><title>AI spending</title><link>https://example.com/' + str(i) + '</link><pubDate>' + timestamp + '</pubDate></item>'
            for i, timestamp in enumerate(['2026-12-04T06:59:59+09:00', '2026-12-04T07:00:00+09:00', '2026-12-05T06:59:59+09:00', '2026-12-05T07:00:00+09:00'])) + '</channel></rss>'
        class Feed:
            def fetch(self, *args): return rss.encode(), 'https://example.com/rss', 'utf-8'
        source = {"id": "test", "name": "test", "region": "국내", "kind": "media", "sectors": ["ai"], "domains": ["example.com"], "feeds": ["https://example.com/rss"]}
        start, end = window_for(datetime(2026, 12, 5, 7, 10, tzinfo=KST))
        rows, _ = collect([source], CONFIG, start, end, Feed())
        self.assertEqual([a.url for a in rows], ["https://example.com/1", "https://example.com/2"])

    def test_failed_summary_not_reported_as_no_news(self):
        rows = [article()]
        statuses = [{"id": s["id"], "name": s["name"], "status": "ok"} for s in SOURCES]
        with tempfile.TemporaryDirectory(dir=TEST_TEMP) as temp, \
                patch('briefing.__main__.collect', return_value=(rows, statuses)), \
                patch('briefing.__main__.enrich', return_value=rows), \
                patch.object(Gemini, 'summarize', side_effect=ServiceError('HTTP 429')):
            report = build(CONFIG, SOURCES, datetime(2026, 12, 5, 7, 10, tzinfo=KST), Http(), Journal(Path(temp) / 'state.json'))
            self.assertIn('ai', report['sector_errors'])
            self.assertIn('뉴스가 없다는 뜻은 아닙니다', render_messages(report, CONFIG)[0])

    def test_long_report_splits_at_complete_html_lines(self):
        accepted, _ = validate_issues(issue(), [article()], 'ai', CONFIG)
        accepted[0]['sources'][0]['url'] += '?q=' + 'x' * 1200
        report = {'date': '2026-12-05', 'window_label': 'test', 'coverage': [], 'issues': accepted * 8}
        messages = render_messages(report, CONFIG)
        self.assertGreater(len(messages), 2)
        self.assertTrue(all(len(message) <= 3800 for message in messages))
        self.assertTrue(all(message.count('<a ') == message.count('</a>') for message in messages))

    def test_no_duplicate_delivery(self):
        class Sender:
            def __init__(self): self.calls = []
            def send(self, chat, text): self.calls.append(text)
        with tempfile.TemporaryDirectory(dir=TEST_TEMP) as temp, patch("briefing.__main__.time.sleep"):
            journal = Journal(Path(temp) / "state.json")
            sender = Sender()
            key = "2026-12-05:rolling_0700"
            send_once(journal, key, ["first", "second"], sender, "123", ["a"], "2026-12-05")
            send_once(journal, key, ["first", "second"], sender, "123", ["a"], "2026-12-05")
            self.assertEqual(sender.calls, ["first", "second"])

    def test_uncertain_delivery_stays_pending(self):
        class Sender:
            def send(self, chat, text): raise DeliveryUncertain("unknown")
        with tempfile.TemporaryDirectory(dir=TEST_TEMP) as temp:
            path = Path(temp) / "state.json"
            journal = Journal(path)
            with self.assertRaises(DeliveryUncertain):
                send_once(journal, "2026-12-05:test", ["one"], Sender(), "123", [], "2026-12-05")
            reloaded = Journal(path)
            with self.assertRaises(ServiceError):
                reloaded.prepare("2026-12-05:test", ["one"])

    def test_known_failure_can_resume(self):
        class Sender:
            def send(self, chat, text): raise ServiceError("HTTP 400")
        with tempfile.TemporaryDirectory(dir=TEST_TEMP) as temp:
            journal = Journal(Path(temp) / "state.json")
            with self.assertRaises(ServiceError):
                send_once(journal, "2026-12-05:test", ["one"], Sender(), "123", [], "2026-12-05")
            self.assertEqual(journal.data["deliveries"]["2026-12-05:test"]["parts"], ["ready"])

    def test_pair_requires_matching_recent_private_message(self):
        with patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "test-token"}):
            bot = Telegram(Http())
            with patch.object(bot, "call", return_value=[{"message": {"chat": {"type": "group", "id": 123}, "text": "/setup abcdefgh123456", "date": 9999999999}}]):
                with self.assertRaises(ServiceError): bot.pair("abcdefgh123456")

    def test_gemini_call_limit_no_paid_fallback(self):
        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}):
            client = Gemini(Http(), CONFIG)
            client.calls = CONFIG["max_model_calls"]
            with self.assertRaises(ServiceError): client.ask("test")


if __name__ == "__main__":
    unittest.main()
