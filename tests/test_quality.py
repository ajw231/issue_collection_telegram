import copy
from datetime import datetime
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from briefing.core import (Article, KST, consumer_in_scope, diversify_issues, feed_entries,
                           relevant_sectors, render_messages, validate_issues, window_for)
from briefing.__main__ import Journal, build, main
from briefing.services import Gemini, Http, ServiceError, collect_corroboration

ROOT = Path(__file__).resolve().parent.parent
CONFIG = json.loads((ROOT / 'tests' / 'fixtures' / 'legacy_config.json').read_text(encoding='utf-8'))
SOURCES = json.loads((ROOT / 'tests' / 'fixtures' / 'legacy_sources.json').read_text(encoding='utf-8'))
TEMP = ROOT / '.local-state'
TEMP.mkdir(exist_ok=True)
QUOTE = 'NVIDIA announced additional AI server capacity for next year.'


def article(identifier='a', source='one'):
    return Article(identifier, source, source, '해외', 'media', 'NVIDIA AI server capacity expansion',
                   f'https://{source}.example.com/{identifier}', '2026-12-04T10:00:00+09:00',
                   QUOTE + ' ' + identifier * 90, 'body', ['ai'], source)


def raw_issue(ids=('a',)):
    return {'issues': [{'title_ko': '엔비디아, 내년 AI 서버 공급 능력 확대 발표',
                       'summary_ko': ['엔비디아가 내년 AI 서버 공급 능력 확대를 발표했다.'],
                       'importance': 3, 'comparison': 'same_fact' if len(ids) > 1 else 'single',
                       'evidence': [{'article_id': i, 'quote': QUOTE, 'origin_group': i} for i in ids]}]}


class QualityTests(unittest.TestCase):
    def test_insurance_and_pensions_are_not_consumer_goods(self):
        for title, excerpt in [
            ("생명보험사 '즉시연금' 분쟁 마무리", '소비자 보호 및 상생기금 조성'),
            ('보험사 보상안 확정', '소비자 소송. 관련 기사: 식품 수출'),
            ('Insurers settle annuity dispute', 'Consumer protection and payments'),
            ('금융소비자 대출 분쟁', '소비자 브랜드 만족도 조사')]:
            with self.subTest(title=title):
                self.assertFalse(consumer_in_scope(title, excerpt))
                self.assertEqual(relevant_sectors(title, excerpt, {'sectors': ['consumer']}, CONFIG), [])

    def test_retail_and_fashion_acquisitions_remain_in_scope(self):
        for title in ('F&F 테일러메이드 지분 양도 통지', 'Retail sales and store openings',
                      '삼양식품 해외 매출 증가', '호텔 예약 증가', 'Nike updates revenue guidance'):
            self.assertTrue(consumer_in_scope(title), title)

    def test_final_validation_rejects_misclassified_financial_issue(self):
        a = article()
        a.sectors = ['consumer']
        a.text = '생명보험사 즉시연금보험 분쟁이 마무리되며 소비자 보상금을 지급한다.'
        data = raw_issue()
        data['issues'][0].update(title_ko='생명보험사 즉시연금 분쟁 마무리', summary_ko=[a.text])
        data['issues'][0]['evidence'][0]['quote'] = a.text
        self.assertEqual(validate_issues(data, [a], 'consumer', CONFIG), ([], 1))

    def test_cannot_cite_an_article_from_another_sector(self):
        self.assertEqual(validate_issues(raw_issue(), [article()], 'consumer', CONFIG), ([], 1))

    def test_single_sector_repair_does_not_break_shared_source_classification(self):
        config = {**CONFIG, 'sectors': {'ai': CONFIG['sectors']['ai']}}
        self.assertEqual(relevant_sectors('NVIDIA AI server expansion', '', {'sectors': ['ai', 'consumer']}, config), ['ai'])

    def test_diversity_breaks_ties_without_overriding_importance(self):
        base = validate_issues(raw_issue(), [article()], 'ai', CONFIG)[0][0]
        first, same, other = [copy.deepcopy(base) for _ in range(3)]
        first['sources'][0].update(name='연합뉴스', region='국내')
        same['sources'][0].update(name='연합뉴스', region='국내')
        same['title'] = '다른 국내 기사'
        other['sources'][0].update(name='CNBC', region='해외')
        self.assertEqual([x['sources'][0]['name'] for x in diversify_issues([first, same, other], 2)], ['연합뉴스', 'CNBC'])
        same['importance'] = 5
        self.assertIs(diversify_issues([first, same, other], 2)[0], same)

    def test_audit_can_add_verified_counterpart_but_not_fabricated_quote(self):
        rows = [article(), article('b', 'two')]
        drafts = validate_issues(raw_issue(), rows, 'ai', CONFIG)[0]
        client = Gemini(Http(), CONFIG)
        with patch.object(client, 'ask', return_value=raw_issue(('a', 'b'))):
            reviewed = client.audit(drafts, rows, 'ai', CONFIG)
        self.assertEqual(reviewed[0]['label'], '복수 출처 대조·자동')
        invented = raw_issue(('a', 'b'))
        invented['issues'][0]['evidence'][1]['quote'] = 'Invented corroboration not present in the supplied source.'
        with patch.object(client, 'ask', return_value=invented):
            self.assertEqual(client.audit(drafts, rows, 'ai', CONFIG), [])

    def test_headline_counterpart_is_not_independent_body_confirmation(self):
        a, b = article(), article('b', 'two')
        b.text, b.evidence_scope = '', 'headline'
        data = raw_issue(('a', 'b'))
        data['issues'][0]['evidence'][1]['quote'] = b.title
        reviewed = validate_issues(data, [a, b], 'ai', CONFIG)[0]
        self.assertEqual(reviewed[0]['label'], '관련 보도·독립 확인 미충족')

    def test_crosscheck_filters_time_publisher_url_and_topic(self):
        def row(title, publisher, url, date='2026-12-04T12:00:00+09:00'):
            return f'<item><title>{title}</title><link>{url}</link><pubDate>{date}</pubDate><source url="{publisher}">Publisher</source></item>'
        xml = '<rss><channel>' + ''.join([
            row('NVIDIA AI server demand grows', 'https://two.example.com', 'https://news.google.com/rss/articles/valid'),
            row('NVIDIA AI server demand grows', 'https://evil.test', 'https://news.google.com/rss/articles/wrong-source'),
            row('NVIDIA AI server demand grows', 'https://two.example.com', 'https://evil.test/wrong-url'),
            row('NVIDIA AI server demand grows', 'https://two.example.com', 'https://news.google.com/rss/articles/old', '2026-12-03T12:00:00+09:00'),
            row('Retail fashion update', 'https://two.example.com', 'https://news.google.com/rss/articles/unrelated')]) + '</channel></rss>'
        self.assertEqual(feed_entries(xml.encode())[0]['source_url'], 'https://two.example.com')
        source = {'id': 'two', 'name': 'Second outlet', 'region': '해외', 'kind': 'media', 'sectors': ['ai'], 'domains': ['two.example.com']}
        a = article()
        drafts = validate_issues(raw_issue(), [a], 'ai', CONFIG)[0]
        start, end = window_for(datetime(2026, 12, 5, 7, 10, tzinfo=KST))
        http = Mock()
        http.fetch.return_value = (xml.encode(), '', 'utf-8')
        found, checks = collect_corroboration(drafts, [a], [source], CONFIG, 'ai', start, end, http)
        self.assertEqual([a.url for a in found], ['https://news.google.com/rss/articles/valid'])
        self.assertEqual(found[0].evidence_scope, 'headline')
        self.assertEqual(checks[0]['discovered'], 1)

    def test_partial_message_explains_missing_ai_and_does_not_say_no_news(self):
        report = {'date': '2026-12-05', 'window_label': 'test', 'coverage': [], 'issues': [],
                  'sector_errors': {'ai': 'Gemini: HTTP 503'}, 'quality_warnings': {}}
        text = render_messages(report, CONFIG)[0]
        self.assertIn('AI 서비스 일시 오류', text)
        self.assertIn('뉴스가 없다는 뜻은 아닙니다', text)
        self.assertIn('retry_ai', text)

    def test_both_sectors_pass_summary_and_crosscheck_audit_in_four_model_calls(self):
        a, c = article(), article('c', 'consumer-source')
        c.title = 'Beauty retailer expands skincare stores'
        c.sectors = ['consumer']
        c.text = 'The beauty retailer announced new skincare stores for next year. ' + 'Details. ' * 20
        consumer = raw_issue(('c',))
        consumer['issues'][0].update(title_ko='뷰티 업체, 내년 스킨케어 매장 확대 발표', summary_ko=['뷰티 업체가 내년 신규 스킨케어 매장 개설을 발표했다.'])
        consumer['issues'][0]['evidence'][0]['quote'] = c.text[:64].strip()
        def response(data):
            return {'candidates': [{'finishReason': 'STOP', 'content': {'parts': [{'text': json.dumps(data)}]}}]}
        outcomes = [response(raw_issue()), response(raw_issue()), response(consumer), response(consumer)]
        coverage = [{'id': s['id'], 'name': s['name'], 'status': 'ok'} for s in SOURCES]
        with tempfile.TemporaryDirectory(dir=TEMP) as folder, \
                patch('briefing.__main__.collect', return_value=([a, c], coverage)), \
                patch('briefing.__main__.enrich', side_effect=lambda rows, *args: rows), \
                patch('briefing.__main__.collect_corroboration', return_value=([], [])), \
                patch('briefing.services.time.sleep'), patch('sys.stdout', new_callable=io.StringIO), \
                patch.dict(os.environ, {'GEMINI_API_KEY': 'test-key'}):
            http = Http()
            with patch.object(http, 'json', side_effect=outcomes) as request:
                report = build(CONFIG, SOURCES, datetime(2026, 12, 5, 7, 10, tzinfo=KST), http, Journal(Path(folder) / 'state.json'))
            self.assertEqual(report['sector_errors'], {})
            self.assertEqual({i['sector'] for i in report['issues']}, {'ai', 'consumer'})
            self.assertEqual((report['model_calls'], report['model_attempts'], request.call_count), (4, 4, 4))
            self.assertIn('consumer-source', report['input_source_stats']['consumer'])


class RepairDeliveryTests(unittest.TestCase):
    def write_inputs(self, root):
        (root / 'config.json').write_text(json.dumps(CONFIG), encoding='utf-8')
        (root / 'sources.json').write_text(json.dumps(SOURCES), encoding='utf-8')

    def report(self, day, errors):
        return {'date': day, 'window_label': 'test', 'coverage': [], 'issues': [], 'sector_errors': errors,
                'candidate_count': 1, 'model_calls': 1, 'model_attempts': 1, 'model_retries': 0}

    def test_partial_delivery_is_failure_then_repair_only_failed_sector(self):
        day = window_for(datetime.now(KST))[1].date().isoformat()
        with tempfile.TemporaryDirectory(dir=TEMP) as folder:
            root = Path(folder)
            self.write_inputs(root)
            sender = Mock()
            with patch('briefing.__main__.ROOT', root), patch('briefing.__main__.Telegram', return_value=sender), \
                    patch('briefing.__main__.time.sleep'), patch('sys.stdout', new_callable=io.StringIO) as log, \
                    patch.dict(os.environ, {'TELEGRAM_CHAT_ID': '123', 'STATE_COMMIT_ENABLED': 'false'}), \
                    patch('briefing.__main__.build', side_effect=[self.report(day, {'ai': 'HTTP 503'}), self.report(day, {})]) as build:
                self.assertEqual(main(['send']), 1)
                self.assertIn('부분 발송 완료', log.getvalue())
                self.assertEqual(sender.send.call_count, 2)
                self.assertEqual(main(['retry_ai']), 0)
                self.assertEqual(set(build.call_args.args[0]['sectors']), {'ai'})
                self.assertEqual(sender.send.call_count, 3)
                self.assertIn('AI 산업', sender.send.call_args.args[1])
                self.assertNotIn('소비재', sender.send.call_args.args[1])
                self.assertEqual(main(['retry_ai']), 0)
                self.assertEqual(main(['send']), 0)
                self.assertEqual(sender.send.call_count, 3)
            state = json.loads((root / '.state' / 'sent.json').read_text(encoding='utf-8'))
            self.assertEqual(state['deliveries'][day + ':' + CONFIG['window']]['failed_sectors'], [])

    def test_legacy_complete_record_allows_one_explicit_ai_supplement(self):
        day = window_for(datetime.now(KST))[1].date().isoformat()
        key = day + ':' + CONFIG['window']
        with tempfile.TemporaryDirectory(dir=TEMP) as folder:
            root = Path(folder)
            self.write_inputs(root)
            (root / '.state').mkdir()
            original = {'status': 'complete', 'hashes': ['existing-consumer-message'], 'parts': ['sent']}
            (root / '.state' / 'sent.json').write_text(json.dumps({'schema': 1, 'deliveries': {key: original}, 'articles': {}}), encoding='utf-8')
            sender = Mock()
            with patch('briefing.__main__.ROOT', root), patch('briefing.__main__.Telegram', return_value=sender), \
                    patch('briefing.__main__.time.sleep'), patch('sys.stdout', new_callable=io.StringIO), \
                    patch.dict(os.environ, {'TELEGRAM_CHAT_ID': '123', 'STATE_COMMIT_ENABLED': 'false'}), \
                    patch('briefing.__main__.build', return_value=self.report(day, {})) as build:
                self.assertEqual(main(['retry_ai']), 0)
                self.assertEqual(main(['retry_ai']), 0)
                self.assertEqual(build.call_count, 1)
                self.assertEqual(sender.send.call_count, 1)
            state = json.loads((root / '.state' / 'sent.json').read_text(encoding='utf-8'))
            self.assertEqual(state['deliveries'][key], original)

    def test_failed_ai_repair_sends_nothing_and_does_not_mark_completion(self):
        day = window_for(datetime.now(KST))[1].date().isoformat()
        with tempfile.TemporaryDirectory(dir=TEMP) as folder:
            root = Path(folder)
            self.write_inputs(root)
            sender = Mock()
            with patch('briefing.__main__.ROOT', root), patch('briefing.__main__.Telegram', return_value=sender), \
                    patch('sys.stdout', new_callable=io.StringIO), \
                    patch.dict(os.environ, {'TELEGRAM_CHAT_ID': '123', 'STATE_COMMIT_ENABLED': 'false'}), \
                    patch('briefing.__main__.build', return_value=self.report(day, {'ai': 'HTTP 503'})):
                with self.assertRaisesRegex(ServiceError, '요청한 모든 분야'):
                    main(['retry_ai'])
                sender.send.assert_not_called()
            self.assertFalse((root / '.state' / 'sent.json').exists())


if __name__ == '__main__':
    unittest.main()
