import copy
from datetime import datetime, timedelta
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from briefing.core import Article, KST, choose_candidates, relevant_sectors, render_messages, validate_issues, window_for
from briefing.__main__ import Journal, build, main, send_once
from briefing.services import ApiHttpError, Gemini, Http, ServiceError, collect, discover_sectors

ROOT = Path(__file__).resolve().parent.parent
# Preserve coverage of the earlier pipeline alongside test_contextual's v6 tests.
CONFIG = json.loads((ROOT / 'tests/fixtures/industry_v5_config.json').read_text(encoding='utf-8'))
SOURCES = json.loads((ROOT / 'sources.json').read_text(encoding='utf-8'))
TEMP = ROOT / '.local-state'
TEMP.mkdir(exist_ok=True)
MORNING = datetime(2026, 12, 5, 7, tzinfo=KST)


def article(sector, identifier=None, source='reuters'):
    identifier = identifier or sector
    title = {'ai_cloud': 'Microsoft cloud capital spending rises', 'memory': 'DRAM prices rise as inventories fall',
             'compute_foundry': 'TSMC capacity investment announced', 'components': 'Ibiden substrate capacity expansion',
             'power': 'Hyundai Electric transformer orders increase', 'batteries': 'Samsung SDI EV battery contract',
             'beauty': 'Cosmetics sales increase', 'food': 'Food exports increase',
             'retail': 'Retail sales increase', 'travel': 'Hotel bookings increase'}[sector]
    return Article(identifier, source, source, '해외', 'media', title, f'https://reuters.com/{identifier}',
                   '2026-12-05T02:00:00+09:00', 'The company reported new orders rising by ten percent from last year. ' + 'Details. ' * 20,
                   'body', [sector], source)


def response(sectors, rows):
    issues = [{'sector': a.sectors[0], 'title_ko': CONFIG['sectors'][a.sectors[0]]['name'] + ' 수주 증가 발표',
               'summary_ko': ['회사가 전년 대비 수주 증가를 발표했다.'], 'importance': 4, 'comparison': 'single',
               'evidence': [{'article_id': a.id, 'quote': a.text[:67].strip(), 'origin_group': a.source_id}]} for a in rows]
    return {'reviewed_sectors': list(sectors), 'issues': issues}


def provider(data):
    return {'candidates': [{'finishReason': 'STOP', 'content': {'parts': [{'text': json.dumps(data)}]}}]}


class IndustryTests(unittest.TestCase):
    def repair_run(self, action='corrected', invalid_audit=False, missing_resolution=False, unknown_initial_id=False):
        a = article('beauty')
        initial = response(['beauty'], [a])
        initial['issues'][0]['evidence'][0]['quote'] = 'This inaccurate quote does not occur anywhere in the supplied source.'
        if unknown_initial_id:
            initial['issues'][0]['evidence'][0]['article_id'] = 'nonexistent-source'
        final = response(['beauty'], [a])
        final['issues'][0]['repair_ref'] = 'repair-1'
        if invalid_audit:
            final['issues'][0]['evidence'][0]['quote'] = initial['issues'][0]['evidence'][0]['quote']
        if action == 'discarded':
            final['issues'] = []
        final['repair_resolutions'] = [{'ref': 'repair-1', 'action': action,
                                        'reason': 'unsupported' if action == 'discarded' else 'corrected'}]
        if missing_resolution:
            final.pop('repair_resolutions')
        config = {**CONFIG, 'sectors': {'beauty': CONFIG['sectors']['beauty']}}
        coverage = [{'id': 'reuters', 'name': 'Reuters', 'status': 'ok'}]
        with tempfile.TemporaryDirectory(dir=TEMP) as folder, patch('briefing.__main__.collect', return_value=([a], coverage)), \
                patch('briefing.__main__.enrich', side_effect=lambda rows, *args: rows), \
                patch('briefing.pipeline.collect_corroboration', return_value=([], [])), \
                patch('briefing.services.time.sleep'), patch('sys.stdout', new_callable=io.StringIO), \
                patch.dict(os.environ, {'GEMINI_API_KEY': 'test-key'}):
            http = Http()
            with patch.object(http, 'json', side_effect=[provider(initial), provider(final)]) as request:
                report = build(config, SOURCES, MORNING, http, Journal(Path(folder) / 'state.json'))
                self.assertEqual(request.call_count, 2)
                audit_prompt = json.loads(request.call_args_list[1].args[2]['contents'][0]['parts'][0]['text'])
        return report, audit_prompt, config

    def test_beauty_validation_failure_is_repaired_in_existing_audit_call(self):
        report, prompt, _ = self.repair_run()
        self.assertEqual(report['sector_errors'], {})
        self.assertEqual(len(report['issues']), 1)
        self.assertEqual((report['model_calls'], report['model_attempts']), (2, 2))
        self.assertEqual(report['repair_results'][0]['outcome'], 'corrected')
        self.assertEqual(prompt['rejected_drafts'][0]['problems'], ['원문에 없는 근거'])
        self.assertEqual(prompt['drafts'], [])

    def test_explicitly_discarded_unsupported_draft_is_a_visible_filter_not_service_error(self):
        report, _, config = self.repair_run(action='discarded')
        self.assertEqual(report['sector_errors'], {})
        self.assertEqual(report['issues'], [])
        self.assertEqual(report['filtered_issues'][0]['reason'], 'unsupported')
        self.assertIn('초안 1건을 제외', '\n'.join(render_messages(report, config)))

    def test_repaired_draft_still_requires_exact_quote_validation(self):
        report, _, _ = self.repair_run(invalid_audit=True)
        self.assertEqual(set(report['sector_errors']), {'beauty'})
        self.assertEqual(report['issues'], [])
        self.assertEqual(report['repair_results'][0]['outcome'], 'still_invalid')
        self.assertEqual([x['stage'] for x in report['validation_rejections']], ['selection', 'audit'])

    def test_omitted_repair_decision_remains_an_error(self):
        report, _, _ = self.repair_run(missing_resolution=True)
        self.assertEqual(report['issues'], [])
        self.assertIn('탈락 초안 재검토 결과 누락', report['sector_errors']['beauty'])

    def test_unknown_initial_article_id_can_be_replaced_only_with_a_verified_input_id(self):
        report, prompt, _ = self.repair_run(unknown_initial_id=True)
        self.assertEqual(report['sector_errors'], {})
        self.assertEqual(prompt['rejected_drafts'][0]['known_article_ids'], [])
        self.assertEqual(report['issues'][0]['article_ids'], ['beauty'])

    def test_diplomatic_special_flight_is_not_travel_but_commercial_travel_policy_remains(self):
        source = {'sectors': ['travel']}
        title = '고려항공, 김정은 방중 기간 평양-톈진 간 비정기 노선 운항'
        self.assertEqual(relevant_sectors(title, '', source, CONFIG), [])
        a = article('travel')
        raw = response(['travel'], [a])
        raw['issues'][0].update(title_ko=title, summary_ko=['김정은 방문 기간 고려항공 여객기가 왕복 운항했다.'])
        diagnostics = []
        self.assertEqual(validate_issues(raw, [a], 'travel', CONFIG, diagnostics=diagnostics), ([], 1))
        self.assertEqual(diagnostics[0]['reason'], '여행업과 무관한 정치행사 이동')
        for commercial in ['대통령, 관광객 비자 면제 확대 발표…항공 여객 수요 증가 예상',
                           'President announces tourism policy that cuts ticket taxes for airlines']:
            self.assertEqual(relevant_sectors(commercial, '', source, CONFIG), ['travel'])

    def test_validation_records_exact_failure_categories_without_source_text(self):
        a = article('memory')
        for mistake, expected in [('quote', '원문에 없는 근거'), ('sector', '분야가 다른 기사'),
                                  ('id', '입력 목록에 없는 기사 ID'), ('format', '요약 필드 누락 또는 형식 오류')]:
            raw = response(['memory'], [a])
            sector = 'memory'
            if mistake == 'quote':
                raw['issues'][0]['evidence'][0]['quote'] = 'UNTRUSTED invented quote that must not appear in diagnostic logs'
            elif mistake == 'sector':
                sector = 'power'
            elif mistake == 'id':
                raw['issues'][0]['evidence'][0]['article_id'] = 'UNTRUSTED missing ID'
            else:
                raw['issues'][0]['importance'] = 'UNTRUSTED malformed value'
            diagnostics = []
            accepted, rejected = validate_issues(raw, [a], sector, CONFIG, diagnostics=diagnostics)
            self.assertEqual((accepted, rejected), ([], 1))
            self.assertEqual(diagnostics, [{'sector': sector, 'issue_index': 1, 'reason': expected}])
            self.assertNotIn('UNTRUSTED', json.dumps(diagnostics))

    def test_twelve_hour_edges_and_midnight(self):
        for now, expected in [(MORNING, MORNING), (MORNING + timedelta(hours=12), MORNING + timedelta(hours=12)),
                              (MORNING - timedelta(seconds=1), MORNING - timedelta(hours=12)),
                              (MORNING.replace(hour=0), MORNING - timedelta(hours=12)),
                              (MORNING + timedelta(hours=11, minutes=59), MORNING)]:
            start, end = window_for(now, 'half_day')
            self.assertEqual(end, expected)
            self.assertEqual(end - start, timedelta(hours=12))

    def test_industry_keywords_and_companies_do_not_require_ai(self):
        all_sources = {'sectors': list(CONFIG['sectors'])}
        cases = [('AWS cloud sales guidance', 'ai_cloud'), ('Amazon capital spending guidance', 'ai_cloud'),
                 ('DRAM 가격 인상 및 NAND 감산', 'memory'), ('SK하이닉스 실적 발표', 'memory'),
                 ('HBM4E 공급 확대', 'memory'), ('DDR5 재고 감소', 'memory'),
                 ('TSMC capacity investment announced', 'compute_foundry'), ('삼성전기 FC-BGA 증설', 'components'),
                 ('효성중공업 변압기 수주', 'power'), ('GE Vernova order backlog grows', 'power'),
                 ('HD현대일렉트릭 북미 매출 증가', 'power'), ('삼성SDI 전기차 배터리 공급계약', 'batteries'),
                 ('LG Energy Solution expands ESS capacity', 'batteries')]
        for title, sector in cases:
            with self.subTest(title=title):
                self.assertIn(sector, relevant_sectors(title, '', all_sources, CONFIG))
        self.assertNotIn('ai_cloud', relevant_sectors('Retail sales increase', '', all_sources, CONFIG))
        self.assertEqual(relevant_sectors('생명보험사 즉시연금 분쟁', '소비자 보호. 관련기사: 화장품', all_sources, CONFIG), [])

    def test_three_domestic_and_foreign_core_sources_for_every_sector(self):
        for sector in CONFIG['sectors']:
            for region in ('국내', '해외'):
                core = [s for s in SOURCES if sector in s['sectors'] and s['region'] == region and not s.get('supplemental')]
                self.assertEqual(len(core), 3, (sector, region))

    def test_core_outlets_not_displaced_by_alphabetically_earlier_official_feeds(self):
        rows = []
        for s in SOURCES:
            if 'ai_cloud' in s['sectors']:
                a = article('ai_cloud', s['id'], s['id'])
                a.region = s['region']
                rows.append(a)
        core = {s['id'] for s in SOURCES if not s.get('supplemental')}
        chosen = choose_candidates(rows, 'ai_cloud', 8, core)
        self.assertTrue({'yonhap', 'etnews', 'thelec', 'reuters', 'cnbc', 'techcrunch'} <= {a.source_id for a in chosen})

    def test_sector_discovery_runs_even_when_regular_feed_succeeds(self):
        source = next(s for s in SOURCES if s['id'] == 'yonhap')
        config = {**CONFIG, 'sectors': {'memory': CONFIG['sectors']['memory']}}
        xml = b'<rss><channel><item><title>DRAM pricing</title><link>https://yna.co.kr/a</link><pubDate>2026-12-05T02:00:00+09:00</pubDate></item></channel></rss>'
        http = Mock()
        http.fetch.return_value = (xml, '', 'utf-8')
        with patch('briefing.services.discover_sectors', return_value=([], [])) as discovery:
            rows, coverage = collect([source], config, MORNING - timedelta(hours=12), MORNING, http)
        discovery.assert_called_once()
        self.assertEqual(len(rows), 1)
        self.assertEqual(coverage[0]['status'], 'ok')

    def test_discovery_rejects_wrong_publisher_and_end_boundary(self):
        source = next(s for s in SOURCES if s['id'] == 'reuters')
        config = {**CONFIG, 'sectors': {'power': CONFIG['sectors']['power']}}
        def row(name, publisher, date):
            return f'<item><title>Hyundai Electric transformer orders</title><link>https://news.google.com/{name}</link><pubDate>{date}</pubDate><source url="{publisher}">Outlet</source></item>'
        xml = ('<rss><channel>' + row('valid', 'https://reuters.com', '2026-12-04T19:00:00+09:00')
               + row('wrong', 'https://reuters.com.evil.test', '2026-12-05T02:00:00+09:00')
               + row('later', 'https://reuters.com', MORNING.isoformat()) + '</channel></rss>').encode()
        http = Mock()
        http.fetch.return_value = (xml, '', 'utf-8')
        found, status = discover_sectors([source], config, MORNING - timedelta(hours=12), MORNING, http)
        self.assertEqual([a.url for a in found], ['https://news.google.com/valid'])
        self.assertEqual(status[0]['usable'], 1)

    def test_all_ten_sectors_in_four_model_calls(self):
        rows = [article(s) for s in CONFIG['sectors']]
        industry = list(CONFIG['sectors'])[:6]
        consumer = list(CONFIG['sectors'])[6:]
        outputs = [provider(response(industry, rows[:6]))] * 2 + [provider(response(consumer, rows[6:]))] * 2
        coverage = [{'id': s['id'], 'name': s['name'], 'status': 'ok'} for s in SOURCES]
        with tempfile.TemporaryDirectory(dir=TEMP) as folder, patch('briefing.__main__.collect', return_value=(rows, coverage)), \
                patch('briefing.__main__.enrich', side_effect=lambda rows, *args: rows), \
                patch('briefing.pipeline.collect_corroboration', return_value=([], [])), \
                patch('briefing.services.time.sleep'), patch('sys.stdout', new_callable=io.StringIO), \
                patch.dict(os.environ, {'GEMINI_API_KEY': 'test-key'}):
            http = Http()
            with patch.object(http, 'json', side_effect=outputs) as request:
                report = build(CONFIG, SOURCES, MORNING, http, Journal(Path(folder) / 'state.json'))
        self.assertEqual(report['sector_errors'], {})
        self.assertEqual({i['sector'] for i in report['issues']}, set(CONFIG['sectors']))
        self.assertEqual((report['model_calls'], request.call_count), (4, 4))
        self.assertEqual(report['edition'], '오전판')

    def test_third_response_failure_is_retried_or_reported_without_losing_industry(self):
        rows = [article(s) for s in CONFIG['sectors']]
        industry, consumer = list(CONFIG['sectors'])[:6], list(CONFIG['sectors'])[6:]
        broken = provider({})
        broken['candidates'][0]['content']['parts'][0]['text'] = '{"issues":'
        broken['usageMetadata'] = {'candidatesTokenCount': 1001}
        coverage = [{'id': s['id'], 'name': s['name'], 'status': 'ok'} for s in SOURCES]
        for recover in (True, False):
            with self.subTest(recover=recover):
                outputs = [provider(response(industry, rows[:6]))] * 2 + [broken]
                outputs += [provider(response(consumer, rows[6:]))] * 2 if recover else [broken] * 2
                with tempfile.TemporaryDirectory(dir=TEMP) as folder, \
                        patch('briefing.__main__.collect', return_value=(rows, coverage)), \
                        patch('briefing.__main__.enrich', side_effect=lambda rows, *args: rows), \
                        patch('briefing.pipeline.collect_corroboration', return_value=([], [])), \
                        patch('briefing.services.time.sleep'), patch('sys.stdout', new_callable=io.StringIO), \
                        patch.dict(os.environ, {'GEMINI_API_KEY': 'test-key'}):
                    http = Mock()
                    http.json.side_effect = outputs
                    report = build(CONFIG, SOURCES, MORNING, http, Journal(Path(folder) / 'state.json'))
                self.assertEqual(report['model_attempts'], 5)
                self.assertEqual(report['model_retries'], 1 if recover else 2)
                self.assertEqual(report['model_calls'], 4 if recover else 3)
                self.assertEqual(set(report['sector_errors']), set() if recover else set(consumer))
                self.assertEqual({i['sector'] for i in report['issues']}, set(CONFIG['sectors']) if recover else set(industry))
                self.assertEqual(report['model_responses'][2]['parse_status'], 'invalid_json')
                self.assertEqual(report['model_responses'][2]['output_tokens'], 1001)
                self.assertEqual(report['model_responses'][2]['finish_reason'], 'STOP')

    def test_group_review_must_account_for_every_sector(self):
        client = Gemini(Http(), CONFIG)
        for invalid in [{'issues': []}, {'reviewed_sectors': ['memory'], 'issues': []},
                        {'reviewed_sectors': ['memory', 'power'], 'issues': [{'sector': 'unknown'}]}]:
            with patch.object(client, 'ask', return_value=invalid), self.assertRaises(ServiceError):
                client.group_request([article('memory'), article('power')], ['memory', 'power'], CONFIG, 6)

    def test_schema_recovery_retains_consumer_repair_and_all_sector_validation(self):
        rows = [article(s) for s in CONFIG['sectors']]
        industry, consumer = list(CONFIG['sectors'])[:6], list(CONFIG['sectors'])[6:]
        initial = response(consumer, rows[6:])
        initial['issues'][1]['evidence'][0]['quote'] = 'An invented statement that never appeared in the supplied news.'
        audited = response(consumer, rows[6:])
        audited['issues'][1]['repair_ref'] = 'repair-1'
        audited['repair_resolutions'] = [{'ref': 'repair-1', 'action': 'corrected', 'reason': 'corrected'}]
        coverage = [{'id': s['id'], 'name': s['name'], 'status': 'ok'} for s in SOURCES]
        for failure_at in (0, 3):
            with self.subTest(failure_at=failure_at):
                outputs = [provider(response(industry, rows[:6]))] * 2 + [provider(initial), provider(audited)]
                outputs.insert(failure_at, ApiHttpError(400, {'api_status': 'INVALID_ARGUMENT',
                               'error_reason': 'schema_complexity', 'api_fields': []}))
                with tempfile.TemporaryDirectory(dir=TEMP) as folder, \
                        patch('briefing.__main__.collect', return_value=(rows, coverage)), \
                        patch('briefing.__main__.enrich', side_effect=lambda rows, *args: rows), \
                        patch('briefing.pipeline.collect_corroboration', return_value=([], [])), \
                        patch('briefing.services.time.sleep'), patch('sys.stdout', new_callable=io.StringIO), \
                        patch.dict(os.environ, {'GEMINI_API_KEY': 'test-key'}):
                    http = Mock()
                    http.json.side_effect = outputs
                    report = build(CONFIG, SOURCES, MORNING, http, Journal(Path(folder) / 'state.json'))
                self.assertEqual(report['sector_errors'], {})
                self.assertEqual({i['sector'] for i in report['issues']}, set(CONFIG['sectors']))
                self.assertEqual((report['model_calls'], report['model_attempts'], report['model_retries']), (4, 5, 1))
                self.assertEqual(report['repair_results'][0]['outcome'], 'corrected')
                self.assertEqual(report['model_responses'][failure_at]['error_reason'], 'schema_complexity')
                self.assertEqual(report['model_responses'][failure_at + 1]['schema_mode'], 'json')

    def test_relaxed_api_schema_does_not_allow_invalid_field_values(self):
        a = article('memory')
        changes = [{'importance': 6}, {'importance': True}, {'importance': '5'},
                   {'comparison': 'verified_by_magic'}, {'summary_ko': ['요약 문장입니다.'] * 4},
                   {'evidence': response(['memory'], [a])['issues'][0]['evidence'] * 7}]
        for change in changes:
            raw = response(['memory'], [a])
            raw['issues'][0].update(change)
            with self.subTest(change=change):
                self.assertEqual(validate_issues(raw, [a], 'memory', CONFIG), ([], 1))

    def test_industry_provider_failure_preserves_consumer_digest_and_diagnostics(self):
        rows = [article(s) for s in CONFIG['sectors']]
        consumer = list(CONFIG['sectors'])[6:]
        outputs = [ServiceError('HTTP 503')] * 3 + [provider(response(consumer, rows[6:]))] * 2
        coverage = [{'id': s['id'], 'name': s['name'], 'status': 'ok'} for s in SOURCES]
        with tempfile.TemporaryDirectory(dir=TEMP) as folder, patch('briefing.__main__.collect', return_value=(rows, coverage)), \
                patch('briefing.__main__.enrich', side_effect=lambda rows, *args: rows), \
                patch('briefing.pipeline.collect_corroboration', return_value=([], [])), \
                patch('briefing.services.time.sleep'), patch('sys.stdout', new_callable=io.StringIO), \
                patch.dict(os.environ, {'GEMINI_API_KEY': 'test-key'}):
            http = Http()
            with patch.object(http, 'json', side_effect=outputs):
                report = build(CONFIG, SOURCES, MORNING, http, Journal(Path(folder) / 'state.json'))
        self.assertEqual(set(report['sector_errors']), set(list(CONFIG['sectors'])[:6]))
        self.assertEqual({i['sector'] for i in report['issues']}, set(consumer))
        self.assertEqual((report['model_attempts'], report['model_retries']), (5, 2))

    def test_total_collection_failure_retains_report_without_model_calls(self):
        coverage = [{'id': s['id'], 'name': s['name'], 'status': 'failed'} for s in SOURCES]
        with tempfile.TemporaryDirectory(dir=TEMP) as folder, patch('briefing.__main__.collect', return_value=([], coverage)), \
                patch('briefing.__main__.enrich', return_value=[]), patch('briefing.__main__.Gemini') as model, \
                patch('sys.stdout', new_callable=io.StringIO):
            report = build(CONFIG, SOURCES, MORNING, Http(), Journal(Path(folder) / 'state.json'))
            model.assert_not_called()
        self.assertEqual(set(report['sector_errors']), set(CONFIG['sectors']))
        self.assertEqual(report['model_attempts'], 0)

    def test_prompt_budget_preserves_all_sectors_and_excludes_urls(self):
        rows = [article(s, s + str(n)) for s in list(CONFIG['sectors'])[:6] for n in range(8)]
        for a in rows:
            a.text = ('가' * 6500)
            a.url += '?tracking=' + 'z' * 5000
        sectors = list(CONFIG['sectors'])[:6]
        client = Gemini(Http(), CONFIG)
        with patch.object(client, 'ask', return_value={'reviewed_sectors': sectors, 'issues': []}) as ask:
            client.group_request(rows, sectors, CONFIG, 10)
        prompt = ask.call_args.args[0]
        self.assertLessEqual(len(prompt), CONFIG['max_prompt_chars'])
        self.assertNotIn('https://', prompt)
        self.assertEqual({a['id'] for a in json.loads(prompt)['articles']}, {a.id for a in rows})

    def test_same_day_morning_articles_suppressed_in_evening(self):
        a = article('memory')
        config = {**CONFIG, 'sectors': {'memory': CONFIG['sectors']['memory']}}
        coverage = [{'id': 'reuters', 'name': 'Reuters', 'status': 'ok'}]
        with tempfile.TemporaryDirectory(dir=TEMP) as folder, patch('briefing.__main__.collect', return_value=([a], coverage)), \
                patch('briefing.__main__.enrich', side_effect=lambda rows, *args: rows), \
                patch('briefing.services.Gemini.group_request') as request, patch('sys.stdout', new_callable=io.StringIO):
            journal = Journal(Path(folder) / 'state.json')
            journal.data['articles'][a.id] = MORNING.isoformat()
            report = build(config, SOURCES, MORNING + timedelta(hours=12), Http(), journal)
            request.assert_not_called()
        self.assertEqual(report['candidate_count'], 0)
        self.assertEqual(report['edition'], '저녁판')

    def test_normal_empty_sectors_do_not_create_ten_messages(self):
        report = {'date': '2026-12-05', 'edition': '오전판', 'window_label': '12시간', 'coverage': [], 'issues': [], 'sector_errors': {}}
        messages = render_messages(report, CONFIG)
        self.assertEqual(len(messages), 1)
        self.assertIn('신규 이슈가 없습니다', messages[0])
        report['sector_errors'] = {'memory': 'HTTP 503'}
        messages = render_messages(report, CONFIG)
        self.assertEqual(len(messages), 2)
        self.assertIn('뉴스가 없다는 뜻은 아닙니다', messages[1])
        self.assertIn('retry_failed', messages[1])

    def test_overview_keeps_all_sectors_and_distinguishes_empty_filtered_failed_and_selected(self):
        a = article('batteries')
        issues, _ = validate_issues(response(['batteries'], [a]), [a], 'batteries', CONFIG)
        report = {'date': '2026-12-05', 'edition': '오전판',
                  'window_label': '12/04 19:00 ~ 12/05 07:00 KST (종료 시각 미포함)',
                  'coverage': [], 'issues': issues, 'sector_errors': {'memory': 'HTTP 503'},
                  'sector_progress': {
                      'ai_cloud': {'reviewed': 8, 'drafts': 0},
                      'memory': {'reviewed': 7}, 'components': {'reviewed': 0, 'collected': 0},
                      'power': {'reviewed': 2, 'drafts': 1, 'duplicates_removed': 1},
                      'batteries': {'reviewed': 8}},
                  'filtered_issues': [{'sector': 'beauty', 'reason': 'unsupported'}],
                  'quality_warnings': {'batteries': ['확보한 근거에서 복수·공식 출처 대조 조건을 충족한 이슈가 없습니다.',
                                                   '해외 후보를 검토했지만 이번 선정 결과에는 포함되지 않았습니다.']}}
        messages = render_messages(report, CONFIG)
        overview = messages[0]
        for details in CONFIG['sectors'].values():
            self.assertIn(details['name'], overview)
        self.assertIn('검토 8건 · 선정 0건 · 검토 후 미선정', overview)
        self.assertIn('검토 7건 · ⚠️ 처리 오류', overview)
        self.assertIn('후보 미확보', overview)
        self.assertIn('다른 부문과 중복 제외', overview)
        self.assertIn('검수 제외 1건', overview)
        self.assertIn('검토 8건 · 선정 1건', overview)
        # Overview + a failed-sector notice + the actual battery message, no seven blank articles.
        self.assertEqual(len(messages), 3)
        battery = messages[-1]
        self.assertIn('<b>⚡ 이차전지 / 26.12.05 오전</b>', battery)
        self.assertIn('[단일 출처]', battery)
        self.assertIn('복수·공식 출처 대조 미충족', battery)
        self.assertGreater(battery.index('ℹ️'), battery.index('↗'))

    def test_schedule_is_0800_1900_2000_kst(self):
        workflow = (ROOT / '.github/workflows/briefing.yml').read_text(encoding='utf-8')
        from briefing.dispatch import SCHEDULES
        self.assertEqual({8, 19, 20}, {hour for hour, _ in SCHEDULES.values()})
        self.assertEqual(workflow.count('cron:'), 3)
        for cron in SCHEDULES:
            self.assertIn(f"cron: '{cron}'", workflow)
        self.assertIn('retry_failed', workflow)
        self.assertIn("vars.ENABLE_DAILY == 'true'", workflow)


class HalfDayDeliveryTests(unittest.TestCase):
    def inputs(self, root):
        (root / 'config.json').write_text(json.dumps(CONFIG), encoding='utf-8')
        (root / 'sources.json').write_text(json.dumps(SOURCES), encoding='utf-8')

    def report(self, errors=None):
        return {'date': '2026-12-05', 'end': MORNING.isoformat(), 'edition': '오전판', 'window_label': '12시간',
                'coverage': [], 'issues': [], 'sector_errors': errors or {}, 'candidate_count': 1,
                'model_calls': 1, 'model_attempts': 1, 'model_retries': 0}

    def test_morning_and_evening_can_both_send_but_rerun_cannot(self):
        with tempfile.TemporaryDirectory(dir=TEMP) as folder:
            root = Path(folder)
            self.inputs(root)
            sender = Mock()
            clock = Mock()
            clock.now.side_effect = [MORNING, MORNING, MORNING + timedelta(hours=12)]
            with patch('briefing.__main__.ROOT', root), patch('briefing.__main__.datetime', clock), \
                    patch('briefing.__main__.Telegram', return_value=sender), patch('briefing.__main__.time.sleep'), \
                    patch('sys.stdout', new_callable=io.StringIO), patch.dict(os.environ, {'TELEGRAM_CHAT_ID': '123', 'STATE_COMMIT_ENABLED': 'false'}), \
                    patch('briefing.__main__.build', return_value=self.report()) as builder:
                # send_once still needs a real ISO date parser while the clock is mocked.
                clock.fromisoformat.side_effect = datetime.fromisoformat
                self.assertEqual(main(['send']), 0)
                self.assertEqual(main(['send']), 0)
                self.assertEqual(main(['scheduled']), 0)
                self.assertEqual(builder.call_count, 2)
            state = json.loads((root / '.state/sent.json').read_text(encoding='utf-8'))
            self.assertEqual(set(state['deliveries']), {'2026-12-05T07:00:half_day', '2026-12-05T19:00:half_day'})
            self.assertEqual(sender.send.call_count, 2)

    def test_repair_failed_subset_and_then_only_remaining_failures(self):
        with tempfile.TemporaryDirectory(dir=TEMP) as folder:
            root = Path(folder)
            self.inputs(root)
            sender = Mock()
            clock = Mock()
            clock.now.return_value = MORNING
            clock.fromisoformat.side_effect = datetime.fromisoformat
            reports = [self.report({'memory': 'HTTP 503', 'power': 'HTTP 503'}), self.report({'power': 'HTTP 503'}), self.report()]
            with patch('briefing.__main__.ROOT', root), patch('briefing.__main__.datetime', clock), \
                    patch('briefing.__main__.Telegram', return_value=sender), patch('briefing.__main__.time.sleep'), \
                    patch('sys.stdout', new_callable=io.StringIO), patch.dict(os.environ, {'TELEGRAM_CHAT_ID': '123', 'STATE_COMMIT_ENABLED': 'false'}), \
                    patch('briefing.__main__.build', side_effect=reports) as builder:
                self.assertEqual(main(['send']), 1)
                self.assertEqual(main(['retry_failed']), 1)
                self.assertEqual(set(builder.call_args.args[0]['sectors']), {'memory', 'power'})
                self.assertEqual(main(['retry_failed']), 0)
                self.assertEqual(set(builder.call_args.args[0]['sectors']), {'power'})
                before = sender.send.call_count
                self.assertEqual(main(['retry_failed']), 0)
                self.assertEqual(sender.send.call_count, before)
            state = json.loads((root / '.state/sent.json').read_text(encoding='utf-8'))
            self.assertEqual(state['deliveries']['2026-12-05T07:00:half_day']['failed_sectors'], [])

    def test_failed_groups_do_not_get_marked_complete(self):
        with tempfile.TemporaryDirectory(dir=TEMP) as folder:
            root = Path(folder)
            self.inputs(root)
            sender = Mock()
            with patch('briefing.__main__.ROOT', root), patch('briefing.__main__.Telegram', return_value=sender), \
                    patch('sys.stdout', new_callable=io.StringIO), patch.dict(os.environ, {'TELEGRAM_CHAT_ID': '123', 'STATE_COMMIT_ENABLED': 'false'}), \
                    patch('briefing.__main__.build', return_value=self.report({s: 'HTTP 503' for s in CONFIG['sectors']})):
                with self.assertRaises(ServiceError):
                    main(['send'])
            sender.send.assert_not_called()
            self.assertFalse((root / '.state/sent.json').exists())

    def test_preview_needs_no_telegram_credentials_and_does_not_send(self):
        with tempfile.TemporaryDirectory(dir=TEMP) as folder:
            root = Path(folder)
            self.inputs(root)
            with patch('briefing.__main__.ROOT', root), patch('briefing.__main__.Telegram') as telegram, \
                    patch('sys.stdout', new_callable=io.StringIO), patch.dict(os.environ, {}, clear=True), \
                    patch('briefing.__main__.build', return_value=self.report()):
                self.assertEqual(main(['preview']), 0)
                telegram.assert_not_called()
            self.assertTrue((root / 'output/report.json').is_file())
            self.assertFalse((root / '.state/sent.json').exists())

    def test_failed_preview_explains_sector_and_validation_reason_before_exit(self):
        with tempfile.TemporaryDirectory(dir=TEMP) as folder:
            root = Path(folder)
            self.inputs(root)
            report = self.report({'memory': '선정된 이슈의 근거 검증 실패'})
            report['validation_rejections'] = [{'sector': 'memory', 'stage': 'selection', 'issue_index': 1,
                                               'reason': '원문에 없는 근거'}]
            with patch('briefing.__main__.ROOT', root), patch('briefing.__main__.Telegram') as telegram, \
                    patch('sys.stdout', new_callable=io.StringIO) as log, patch.dict(os.environ, {}, clear=True), \
                    patch('briefing.__main__.build', return_value=report):
                self.assertEqual(main(['preview']), 1)
                self.assertIn('메모리 (memory): 선정된 이슈의 근거 검증 실패', log.getvalue())
                self.assertIn('selection: 원문에 없는 근거', log.getvalue())
                self.assertIn('종료 코드 1', log.getvalue())
                telegram.assert_not_called()
            saved = json.loads((root / 'output/report.json').read_text(encoding='utf-8'))
            self.assertEqual(saved['status'], 'partial')
            self.assertEqual(saved['validation_rejections'], report['validation_rejections'])


if __name__ == '__main__':
    unittest.main()
