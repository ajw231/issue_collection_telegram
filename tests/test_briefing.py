import copy
from datetime import datetime
import io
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
CONFIG = json.loads((ROOT / "tests" / "fixtures" / "legacy_config.json").read_text(encoding="utf-8"))
SOURCES = json.loads((ROOT / "tests" / "fixtures" / "legacy_sources.json").read_text(encoding="utf-8"))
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
                patch.object(Gemini, 'summarize', side_effect=ServiceError('HTTP 429')), \
                patch('sys.stdout', new_callable=io.StringIO) as log:
            report = build(CONFIG, SOURCES, datetime(2026, 12, 5, 7, 10, tzinfo=KST), Http(), Journal(Path(temp) / 'state.json'))
            self.assertIn('ai', report['sector_errors'])
            self.assertIn('AI 산업 요약·검수 실패: HTTP 429', log.getvalue())
            self.assertIn('Gemini 모델:', log.getvalue())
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
            with patch.object(bot, "call", side_effect=[{"username": "example_bot"}, [
                    {"message": {"chat": {"type": "group", "id": 123}, "text": "/setup abcdefgh123456", "date": 2000000000}}]]), \
                    patch("briefing.services.time.time", return_value=2000000000), patch("sys.stdout", new_callable=io.StringIO):
                with self.assertRaisesRegex(ServiceError, "개인 메시지 없음"):
                    bot.pair("abcdefgh123456")

    def test_gemini_call_limit_no_paid_fallback(self):
        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}):
            client = Gemini(Http(), CONFIG)
            client.calls = CONFIG["max_model_calls"]
            with self.assertRaises(ServiceError): client.ask("test")


class GeminiCompatibilityTests(unittest.TestCase):
    def test_new_model_request_keeps_json_and_no_paid_tools(self):
        response = {"candidates": [{"finishReason": "STOP", "content": {
            "parts": [{"text": '{"ok":true}'}]}}]}
        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-key", "GEMINI_MODEL": "  gemini-3.5-flash-lite  "}):
            http = Http()
            with patch.object(http, "json", return_value=response) as request:
                client = Gemini(http, CONFIG)
                self.assertEqual(client.ask('Return {"ok":true}'), {"ok": True})
            url, domains, payload, headers = request.call_args.args
            self.assertEqual(url, 'https://generativelanguage.googleapis.com/v1beta/models/gemini-3.5-flash-lite:generateContent')
            self.assertEqual(domains, ['generativelanguage.googleapis.com'])
            self.assertEqual(headers, {'x-goog-api-key': 'test-key'})
            self.assertEqual(payload['generationConfig']['responseMimeType'], 'application/json')
            self.assertEqual(payload['generationConfig']['maxOutputTokens'], 6000)
            for option in ('temperature', 'topP', 'topK'):
                self.assertNotIn(option, payload['generationConfig'])
            self.assertNotIn('tools', payload)
            self.assertNotIn('test-key', json.dumps(payload))

    def test_404_identifies_model_without_fallback_or_key_disclosure(self):
        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-key", "GEMINI_MODEL": "gemini-2.5-flash-lite"}):
            http = Http()
            with patch.object(http, "json", side_effect=ServiceError('HTTP 404')) as request:
                client = Gemini(http, CONFIG)
                with self.assertRaises(ServiceError) as error:
                    client.ask('test')
            self.assertIn('gemini-2.5-flash-lite', str(error.exception))
            self.assertIn('HTTP 404', str(error.exception))
            self.assertIn('GEMINI_MODEL', str(error.exception))
            self.assertNotIn('test-key', str(error.exception))
            self.assertEqual(request.call_count, 1)


class GeminiRetryTests(unittest.TestCase):
    response = {"candidates": [{"finishReason": "STOP", "content": {
        "parts": [{"text": '{"ok":true}'}]}}], "usageMetadata": {"totalTokenCount": 10}}

    def test_transient_error_retries_same_request_then_succeeds(self):
        for status in (502, 503, 504):
            with self.subTest(status=status), \
                    patch.dict(os.environ, {"GEMINI_API_KEY": "private-key", "GEMINI_MODEL": "gemini-3.5-flash-lite"}), \
                    patch('briefing.services.time.sleep') as sleep, \
                    patch('briefing.services.random.uniform', return_value=1), \
                    patch('sys.stdout', new_callable=io.StringIO) as log:
                http = Http()
                with patch.object(http, 'json', side_effect=[ServiceError(f'HTTP {status}'), self.response]) as request:
                    client = Gemini(http, CONFIG)
                    self.assertEqual(client.ask('private prompt'), {'ok': True})
                self.assertEqual(request.call_args_list[0], request.call_args_list[1])
                sleep.assert_called_once_with(21)
                self.assertEqual((client.calls, client.attempts, client.retries), (1, 2, 1))
                self.assertEqual(client.usage, [{'totalTokenCount': 10}])
                self.assertNotIn('private-key', log.getvalue())
                self.assertNotIn('private prompt', log.getvalue())

    def test_persistent_503_stops_after_two_retries(self):
        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}), \
                patch('briefing.services.time.sleep') as sleep, \
                patch('briefing.services.random.uniform', return_value=0), \
                patch('sys.stdout', new_callable=io.StringIO):
            http = Http()
            with patch.object(http, 'json', side_effect=ServiceError('HTTP 503')) as request:
                client = Gemini(http, CONFIG)
                with self.assertRaisesRegex(ServiceError, '재시도 2회를 소진'):
                    client.ask('test')
            self.assertEqual(request.call_count, 3)
            self.assertEqual([call.args[0] for call in sleep.call_args_list], [20, 40])
            self.assertEqual((client.calls, client.attempts, client.retries), (1, 3, 2))

    def test_retry_budget_is_shared_across_all_sector_tasks(self):
        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}), \
                patch('briefing.services.time.sleep'), \
                patch('briefing.services.random.uniform', return_value=0), \
                patch('sys.stdout', new_callable=io.StringIO):
            http = Http()
            outcomes = [ServiceError('HTTP 503'), self.response, ServiceError('HTTP 503'),
                        self.response, ServiceError('HTTP 503'), self.response]
            with patch.object(http, 'json', side_effect=outcomes) as request:
                client = Gemini(http, CONFIG)
                client.ask('first')
                client.ask('second')
                with self.assertRaisesRegex(ServiceError, '재시도 2회를 소진'):
                    client.ask('third')
                client.ask('fourth')
                with self.assertRaisesRegex(ServiceError, '실행당 AI 호출 상한'):
                    client.ask('fifth')
            self.assertEqual(request.call_count, 6)
            self.assertEqual((client.calls, client.attempts, client.retries), (4, 6, 2))

    def test_client_errors_do_not_trigger_retry_or_fallback(self):
        for status in (400, 401, 403, 404, 429):
            with self.subTest(status=status), patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}), \
                    patch('briefing.services.time.sleep') as sleep, patch('sys.stdout', new_callable=io.StringIO):
                http = Http()
                with patch.object(http, 'json', side_effect=ServiceError(f'HTTP {status}')) as request:
                    client = Gemini(http, CONFIG)
                    with self.assertRaisesRegex(ServiceError, f'HTTP {status}'):
                        client.ask('test')
                self.assertEqual(request.call_count, 1)
                self.assertEqual(client.retries, 0)
                sleep.assert_not_called()

    def test_invalid_generated_json_stops_at_shared_retry_limit(self):
        response = copy.deepcopy(self.response)
        response['candidates'][0]['content']['parts'][0]['text'] = '{"ok":'
        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}), \
                patch('briefing.services.time.sleep') as sleep, patch('sys.stdout', new_callable=io.StringIO):
            http = Http()
            with patch.object(http, 'json', return_value=response) as request:
                client = Gemini(http, CONFIG)
                with self.assertRaisesRegex(ServiceError, 'invalid_json.*재시도 2회를 소진'):
                    client.ask('test')
            self.assertEqual(request.call_count, 3)
            self.assertEqual(client.retries, 2)
            self.assertEqual(sleep.call_count, 2)


class PairDiagnosticsTests(unittest.TestCase):
    code = "abcdefgh123456"
    now = 2000000000
    chat = 987654321

    def message(self, age=10, chat=None, text=None):
        return {"message": {"chat": {"type": "private", "id": self.chat if chat is None else chat},
                            "text": "/setup " + self.code if text is None else text, "date": self.now - age}}

    def run_pair(self, updates, error=None):
        with patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "private-test-token"}), \
                patch("briefing.services.time.time", return_value=self.now), \
                patch("sys.stdout", new_callable=io.StringIO) as log:
            bot = Telegram(Http())
            with patch.object(bot, "call", side_effect=[{"username": "example_bot"}, updates]) as api, \
                    patch.object(bot, "send", return_value=True) as send:
                if error:
                    with self.assertRaisesRegex(ServiceError, error) as caught:
                        bot.pair(self.code)
                    send.assert_not_called()
                    output = log.getvalue() + str(caught.exception)
                else:
                    self.assertTrue(bot.pair(self.code))
                    send.assert_called_once()
                    self.assertEqual(send.call_args.args[0], str(self.chat))
                    self.assertIn("<code>" + str(self.chat) + "</code>", send.call_args.args[1])
                    output = log.getvalue()
                self.assertEqual([call.args[0] for call in api.call_args_list], ["getMe", "getUpdates"])
                self.assertNotIn("offset", api.call_args_list[1].args[1])
                for private_value in (str(self.chat), self.code, "private-test-token", "secret unrelated message"):
                    self.assertNotIn(private_value, output)
                self.assertIn("@example_bot", output)
                self.assertIn("실행 시각(KST)", output)
                return output

    def test_success_only_returns_id_to_verified_private_chat(self):
        self.run_pair([self.message(), self.message(text="secret unrelated message")])

    def test_empty_queue_explains_bot_identity_and_new_run(self):
        self.run_pair([], "수신 대기 없음")

    def test_wrong_code_is_distinct_from_missing_private_message(self):
        self.run_pair([self.message(text="/start")], "코드 불일치")

    def test_expired_code_reports_age_and_exact_hour_boundary(self):
        for age in (3600, 7200):
            with self.subTest(age=age):
                output = self.run_pair([self.message(age=age)], "연결 메시지 만료")
                self.assertIn(f"{age}초", output)

    def test_future_date_is_not_accepted_as_recent(self):
        self.run_pair([self.message(age=-10)], "메시지 시각 오류")

    def test_shared_code_across_chats_fails_without_sending(self):
        self.run_pair([self.message(), self.message(chat=456)], "여러 대화에서 코드 일치")

    def test_multiple_messages_from_same_chat_still_pair(self):
        self.run_pair([self.message(age=3599), self.message()])

    def test_full_queue_warns_without_consuming_updates(self):
        output = self.run_pair([self.message(text="/start")] * 100, "코드 불일치")
        self.assertIn("조회 한도 100개 도달", output)


if __name__ == "__main__":
    unittest.main()
