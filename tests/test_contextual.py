import copy
from datetime import datetime, timedelta
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from briefing.__main__ import Journal, build
from briefing.core import (Article, KST, candidate_sectors, choose_review_candidates, merge_candidate,
                           relevant_sectors, render_messages, validate_issues)
from briefing.services import Gemini, Http, ServiceError, collect, discover_sectors

ROOT = Path(__file__).resolve().parent.parent
CONFIG = json.loads((ROOT / 'config.json').read_text(encoding='utf-8'))
SOURCES = json.loads((ROOT / 'sources.json').read_text(encoding='utf-8'))
NOW = datetime(2026, 12, 5, 19, tzinfo=KST)


def article(sector, number=0, title=None, source='reuters', lane='industry'):
    identifier = f'{sector}-{number}'
    title = title or f'Company {number} announces new industry orders'
    text = f'Company {number} reported new supply agreements and sales growth in the current quarter.'
    return Article(identifier, source, source, '해외', 'media', title, 'https://reuters.com/' + identifier,
                   (NOW - timedelta(hours=2)).isoformat(), text, 'body', [sector], source,
                   discovery={sector: [lane]})


def result(sectors, rows):
    issues = []
    for a in rows:
        sector = a.sectors[0]
        issues.append({'sector': sector, 'title_ko': CONFIG['sectors'][sector]['name'] + ' 기업 신규 공급계약 발표 ' + a.id,
                       'summary_ko': ['회사가 신규 공급계약과 매출 증가를 발표했다.'], 'importance': 2,
                       'comparison': 'single', 'event_type': 'company', 'policy_stage': 'not_policy',
                       'scope_quote': a.text, 'evidence': [{'article_id': a.id, 'quote': a.text, 'origin_group': a.source_id}]})
    return {'reviewed_sectors': list(sectors), 'issues': issues,
            'sector_reviews': [{'sector': s, 'relevant_ids': [a.id for a in rows if s in a.sectors],
                                'reason': 'target_met' if sum(s in a.sectors for a in rows) >= 3 else 'few_relevant'} for s in sectors]}


def provider(data):
    return {'candidates': [{'finishReason': 'STOP', 'content': {'parts': [{'text': json.dumps(data)}]}}]}


class ContextualTests(unittest.TestCase):
    def test_targets_fit_each_group_and_keep_request_count(self):
        self.assertEqual(CONFIG['max_candidates_per_sector'], 32)
        self.assertEqual(CONFIG['max_issues_per_sector'], 5)
        self.assertEqual(CONFIG['target_min_issues_per_sector'], 3)
        self.assertEqual(CONFIG['max_model_calls'], 4)
        for group, details in CONFIG['groups'].items():
            count = sum(s['group'] == group for s in CONFIG['sectors'].values())
            self.assertGreaterEqual(details['max_issues'], 5 * count)

    def test_unknown_headline_is_not_dropped_before_semantic_review(self):
        source = next(s for s in SOURCES if s['id'] == 'reuters')
        title = 'Senators reach compromise on a long-delayed permitting overhaul'
        self.assertEqual(relevant_sectors(title, '', source, CONFIG), [])
        self.assertIn('power', candidate_sectors(title, '', source, CONFIG))
        tech = next(s for s in SOURCES if s['id'] == 'etnews')
        self.assertIn('power', candidate_sectors('새 공장 주문 확대', '', tech, CONFIG))

    def test_regular_feed_keeps_unclassified_event_in_window(self):
        source = next(s for s in SOURCES if s['id'] == 'etnews')
        title = 'Senators reach compromise on a long-delayed permitting overhaul'
        xml = f'<rss><channel><item><title>{title}</title><link>https://www.etnews.com/update</link><pubDate>2026-12-05T12:00:00+09:00</pubDate></item></channel></rss>'.encode()
        http = Mock()
        http.fetch.return_value = (xml, '', 'utf-8')
        config = {**CONFIG, 'sector_discovery': False}
        with patch('briefing.services.discovery_url', return_value='https://news.google.com/search'):
            rows, _ = collect([source], config, NOW - timedelta(hours=12), NOW, http)
        self.assertEqual(len(rows), 1)
        self.assertIn('power', rows[0].sectors)

    def test_policy_discovery_does_not_reapply_title_keyword_gate(self):
        source = next(s for s in SOURCES if s['id'] == 'reuters')
        config = {**CONFIG, 'sectors': {'power': CONFIG['sectors']['power']}}
        title = 'Senators reach compromise on a long-delayed permitting overhaul'
        xml = f'<rss><channel><item><title>{title}</title><link>https://news.google.com/policy</link><pubDate>2026-12-05T12:00:00+09:00</pubDate><source url="https://reuters.com">Reuters</source></item></channel></rss>'.encode()
        http = Mock()
        http.fetch.return_value = (xml, '', 'utf-8')
        rows, statuses = discover_sectors([source], config, NOW - timedelta(hours=12), NOW, http)
        self.assertEqual(len(statuses), 3)
        self.assertEqual({x['lane'] for x in statuses}, {'policy', 'industry', 'company'})
        self.assertEqual(len(rows), 1)
        self.assertEqual(set(rows[0].discovery['power']), {'policy', 'industry', 'company'})

    def test_candidate_budget_preserves_all_discovery_lanes(self):
        rows = []
        for n, lane in enumerate(('official', 'policy', 'company', 'industry', 'feed')):
            for i in range(30):
                a = article('power', n * 30 + i, lane=lane)
                a.source_id = ['reuters', 'cnbc', 'utilitydive'][i % 3]
                a.region = '국내' if i % 2 else '해외'
                if lane == 'official':
                    a.kind = 'official'
                rows.append(a)
        chosen = choose_review_candidates(rows, 'power', CONFIG)
        self.assertEqual(len(chosen), 32)
        self.assertEqual(len({a.url for a in chosen}), 32)
        self.assertEqual({lane for a in chosen for lane in a.discovery['power']}, {'official', 'policy', 'company', 'industry', 'feed'})
        self.assertEqual({a.region for a in chosen}, {'국내', '해외'})

    def test_official_notices_do_not_displace_sector_news(self):
        notices = [article('power', n, title='Routine congressional notice', source='congress', lane='official')
                   for n in range(40)]
        for a in notices:
            a.kind, a.text = 'official', ''
        policy = [article('power', 100 + n, lane='policy') for n in range(3)]
        picked = choose_review_candidates(notices + policy, 'power', CONFIG)
        self.assertEqual(len(picked), 5)
        self.assertTrue(all(a in picked for a in policy))

    def test_empty_policy_search_broadens_and_keeps_time_and_source_checks(self):
        from urllib.parse import parse_qs, urlsplit
        source = next(s for s in SOURCES if s['id'] == 'reuters')
        config = {**CONFIG, 'sectors': {'power': CONFIG['sectors']['power']}}
        def fetch(url, domains):
            query = parse_qs(urlsplit(url).query)['q'][0]
            items = ''
            if 'bill OR permit' in query:
                for name, day, host in [('new', '05', 'reuters.com'), ('old', '04', 'reuters.com'), ('other', '05', 'example.com')]:
                    items += (f'<item><title>Committee vote {name}</title><link>https://news.google.com/{name}</link>'
                              f'<pubDate>2026-12-{day}T11:00:00+09:00</pubDate><source url="https://{host}">X</source></item>')
            return ('<rss><channel>' + items + '</channel></rss>').encode(), '', 'utf-8'
        http = Mock()
        http.fetch.side_effect = fetch
        rows, statuses = discover_sectors([source], config, NOW - timedelta(hours=12), NOW, http)
        self.assertEqual([a.title for a in rows], ['Committee vote new'])
        policy = next(x for x in statuses if x['lane'] == 'policy')
        self.assertTrue(policy['expanded_search'])
        self.assertEqual((policy['usable'], http.fetch.call_count), (1, 5))

    def test_duplicate_urls_keep_both_discovery_paths(self):
        a, b = article('power', lane='feed'), article('power', lane='policy')
        merge_candidate(a, b)
        self.assertEqual(a.discovery['power'], ['feed', 'policy'])

    def test_bitcoin_circulating_supply_is_rejected_even_with_exact_quotes(self):
        for sector in ('retail', 'beauty', 'food', 'travel'):
            a = article(sector, title='비트코인 가격 급락으로 전체 유통량의 58%가 손실권 진입')
            a.text = '비트코인 전체 유통량의 58.1%가 손실 상태에 놓였다.'
            raw = result([sector], [a])
            raw['issues'][0]['title_ko'] = a.title
            diagnostics = []
            self.assertEqual(validate_issues(raw, [a], sector, CONFIG, diagnostics=diagnostics), ([], 1))
            self.assertEqual(diagnostics[0]['reason'], '소비재와 무관한 가상자산 시황')

    def test_retail_payment_business_event_is_not_excluded_just_for_bitcoin(self):
        a = article('retail', title='온라인 쇼핑몰, 비트코인 결제 지원 도입')
        raw = result(['retail'], [a])
        self.assertEqual(len(validate_issues(raw, [a], 'retail', CONFIG)[0]), 1)

    def test_scope_quote_and_policy_stage_remain_required(self):
        a = article('power')
        for changes in ({'scope_quote': 'This does not occur in the supplied article'},
                        {'event_type': 'policy', 'policy_stage': 'not_policy'}, {'policy_stage': 'enacted'}):
            raw = result(['power'], [a])
            raw['issues'][0].update(changes)
            self.assertEqual(validate_issues(raw, [a], 'power', CONFIG), ([], 1))

    def test_single_chamber_passage_is_displayed_as_that_stage(self):
        a = article('power', title='Senate passes energy permitting bill; House vote still pending')
        a.text = a.title
        raw = result(['power'], [a])
        raw['issues'][0].update(event_type='policy', policy_stage='one_chamber', title_ko='미 상원, 에너지 인허가 법안 통과…하원 표결 남아')
        issues, rejected = validate_issues(raw, [a], 'power', CONFIG)
        self.assertEqual(rejected, 0)
        report = {'date': '2026-12-05', 'edition': '저녁판', 'window_label': '12시간', 'coverage': [], 'issues': issues, 'sector_errors': {}}
        rendered = '\n'.join(render_messages(report, CONFIG))
        self.assertIn('한쪽 의회 통과', rendered)
        self.assertNotIn('법률 성립', rendered)

    def run_build(self, rows, outputs):
        coverage = [{'id': s['id'], 'name': s['name'], 'status': 'ok'} for s in SOURCES]
        with tempfile.TemporaryDirectory(dir=ROOT / '.local-state') as folder, \
                patch('briefing.__main__.collect', return_value=(rows, coverage)), \
                patch('briefing.__main__.enrich', side_effect=lambda rows, *args: rows), \
                patch('briefing.pipeline.collect_corroboration', return_value=([], [])), \
                patch('briefing.services.time.sleep'), patch('sys.stdout', new_callable=io.StringIO), \
                patch.dict(os.environ, {'GEMINI_API_KEY': 'test-key'}):
            http = Mock()
            http.json.side_effect = [provider(x) for x in outputs]
            report = build(CONFIG, SOURCES, NOW, http, Journal(Path(folder) / 'state.json'))
        return report, http

    def test_five_issues_in_each_of_ten_sectors_fit_four_tasks(self):
        sectors = list(CONFIG['sectors'])
        rows = [article(s, n) for s in sectors for n in range(5)]
        industrial = result(sectors[:6], rows[:30])
        consumer = result(sectors[6:], rows[30:])
        report, http = self.run_build(rows, [industrial, industrial, consumer, consumer])
        self.assertEqual(report['sector_errors'], {})
        self.assertEqual(len(report['issues']), 50)
        self.assertEqual((report['model_calls'], report['model_attempts']), (4, 4))
        for sector in sectors:
            self.assertEqual(sum(i['sector'] == sector for i in report['issues']), 5)
            self.assertEqual(report['coverage_targets'][sector]['shortfall'], 0)
        for call in http.json.call_args_list:
            prompt = json.loads(call.args[2]['contents'][0]['parts'][0]['text'])
            self.assertEqual(prompt['target_per_sector'], [3, 5])
            self.assertIn('CONTEXTUAL SCREENING', prompt['task'])

    def test_unused_first_pass_candidates_are_checked_in_the_same_audit(self):
        rows = [article('power', n) for n in range(4)]
        first = result(['power'], rows[:1])
        first['sector_reviews'][0]['relevant_ids'] = [a.id for a in rows[:3]]
        final = result(['power'], rows)
        report, http = self.run_build(rows, [first, final])
        self.assertEqual(len(report['issues']), 3)
        self.assertEqual(report['model_calls'], 2)
        audit = json.loads(http.json.call_args_list[1].args[2]['contents'][0]['parts'][0]['text'])
        self.assertEqual(audit['first_pass_reserve_ids'], {'power': [rows[1].id, rows[2].id]})
        self.assertIn('입력 기사 4 · AI 관련 판정 3 · 초안 1 · 선정 3건', render_messages(report, CONFIG)[0])
        self.assertFalse(any(rows[3].id in i['article_ids'] for i in report['issues']))

    def test_no_fabrication_or_old_news_to_fill_shortfall(self):
        rows = [article('power')]
        one = result(['power'], rows)
        report, _ = self.run_build(rows, [one, one])
        self.assertEqual(len(report['issues']), 1)
        self.assertEqual(report['coverage_targets']['power']['shortfall'], 2)
        self.assertIn('목표 3~5건', '\n'.join(render_messages(report, CONFIG)))

    def test_semantic_review_cannot_reference_missing_candidates(self):
        a = article('power')
        raw = result(['power'], [a])
        raw['sector_reviews'][0]['relevant_ids'] = ['invented-id']
        with patch.object(Gemini, 'ask', return_value=raw):
            model = Gemini(Http(), CONFIG)
            response = model.group_request([a], ['power'], CONFIG, 5)
        self.assertEqual(response['sector_reviews'][0]['relevant_ids'], [])
        self.assertEqual(model.review_diagnostics[0]['warnings']['power'], ['unknown_article_id'])
        self.assertEqual(response['issues'], raw['issues'])

    def test_large_candidate_pool_preserves_every_article_within_prompt_budget(self):
        sectors = list(CONFIG['sectors'])[:6]
        rows = [article(s, n) for s in sectors for n in range(32)]
        for a in rows:
            a.title = a.title * 10
            a.text *= 90
            a.sectors = list(sectors)
        client = Gemini(Http(), CONFIG)
        with patch.object(client, 'ask', return_value=result(sectors, [])) as ask:
            client.group_request(rows, sectors, CONFIG, 30)
        prompt = ask.call_args.args[0]
        self.assertLessEqual(len(prompt), CONFIG['max_prompt_chars'])
        self.assertEqual({a['id'] for a in json.loads(prompt)['articles']}, {a.id for a in rows})

    def test_power_policy_sources_and_three_core_outlets_are_configured(self):
        self.assertTrue({'ferc', 'us_doe', 'us_congress', 'govinfo'} <= {s['id'] for s in SOURCES})
        queries = CONFIG['sectors']['power']['discovery_queries']['en']['policy']
        self.assertIn('energy permitting reform', queries)
        self.assertIn('interconnection reform', queries)
        for sector in CONFIG['sectors']:
            for region in ('국내', '해외'):
                self.assertEqual(sum(sector in s['sectors'] and s['region'] == region and not s.get('supplemental') for s in SOURCES), 3)

    def test_full_industry_audit_with_extra_sources_fits_budget_and_keeps_quotes(self):
        sectors = list(CONFIG['sectors'])[:6]
        rows = [article(s, n) for s in sectors for n in range(47)]
        drafts = []
        for sector in sectors:
            selected = [a for a in rows if a.sectors == [sector]][:5]
            drafts.extend(validate_issues(result([sector], selected), rows, sector, CONFIG)[0])
        for a in rows:
            a.title = (a.title * 12)[:300]
            a.text = 'Background ' * 1000 + a.text
            a.sectors = list(sectors)
            a.discovery = {s: ['feed', 'company', 'policy'] for s in sectors}
        client = Gemini(Http(), CONFIG)
        with patch.object(client, 'ask', return_value=result(sectors, [])) as ask:
            client.group_request(rows, sectors, CONFIG, 30, drafts=drafts)
        prompt = ask.call_args.args[0]
        payload = json.loads(prompt)
        supplied = {a['id']: a for a in payload['articles']}
        self.assertLessEqual(len(prompt), CONFIG['max_prompt_chars'])
        self.assertEqual(set(supplied), {a.id for a in rows})
        self.assertIn('source_catalog', payload)
        for draft in drafts:
            for evidence in draft['evidence']:
                self.assertIn(evidence['quote'], supplied[evidence['article_id']]['text'])
