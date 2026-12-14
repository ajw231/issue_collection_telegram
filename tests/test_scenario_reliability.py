import copy
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from briefing import dispatch
from briefing.__main__ import build, Journal
from briefing.model_response import isolate_repairs
from briefing.services import ServiceError
from test_contextual import article, result, provider
from test_dispatch import NOW


def output(sectors, rows):
    payload = result(sectors, rows)
    for issue in payload['issues']:
        issue.update(importance=4, scope_quote='@e1')
        issue['evidence'][0]['quote'] = '@b1'
    return payload


def corrected(a):
    response = output(a.sectors, [a])
    response['issues'][0]['repair_ref'] = 'repair-1'
    response['repair_resolutions'] = [{'ref': 'repair-1', 'action': 'corrected', 'reason': 'corrected'}]
    return response


class ScenarioReliability(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, GEMINI_API_KEY='dummy', STATE_COMMIT_ENABLED='false'))
        self.enterContext(patch('sys.stdout', new_callable=io.StringIO))
        self.enterContext(patch('briefing.services.time.sleep'))

    def simulate(self, articles, responses, topic='ai'):
        cfg, sources = dispatch.settings(topic)
        coverage = [dict(id=s['id'], name=s['name'], status='ok') for s in sources]
        http = Mock()
        http.json.side_effect = [r if isinstance(r, Exception) else provider(r) for r in responses]
        with patch('briefing.__main__.collect', return_value=(articles, coverage)), \
                patch('briefing.__main__.enrich', side_effect=lambda rows,*a: rows), \
                patch('briefing.pipeline.collect_corroboration', return_value=([],[])):
            report = build(cfg, sources, NOW, http, Journal(self.root / 'fake.json'))
        return report, http

    def test_dec14_bad_repair_after_503_preserves_other_sectors(self):
        sectors = ['ai_cloud', 'memory', 'components']
        rows = [article(s, n) for n, s in enumerate(sectors)]
        selection = output(sectors, rows)
        selection['issues'][0]['evidence'][0]['quote'] = 'invalid'
        audit = output(sectors, rows[1:])
        # Contradiction between 'corrected' and no linked corrected issue.
        audit['repair_resolutions'] = corrected(rows[0])['repair_resolutions']
        report, http = self.simulate(rows, [selection, ServiceError('HTTP 503'), audit, corrected(rows[0])])
        self.assertEqual(report['sector_errors'], {})
        self.assertEqual(report['model_attempts'], 4)
        self.assertCountEqual([i['sector'] for i in report['issues']], sectors)
        self.assertEqual(report['review_diagnostics'][0]['invalid_repairs'], ['repair-1'])
        repair = json.loads(http.json.call_args.args[2]['contents'][0]['parts'][0]['text'])
        self.assertEqual(list(repair['sectors']), ['ai_cloud'])
        self.assertEqual([a['id'] for a in repair['articles']], [rows[0].id])

    def test_unresolved_link_does_not_leak_or_erase_verified_sibling(self):
        sectors = ['memory', 'components']
        a, b = article('memory'), article('components')
        selection = output(sectors, [a, b])
        selection['issues'][0]['evidence'][0]['quote'] = '@b99'
        audit = output(sectors, [b])
        final = corrected(a)
        final['issues'][0]['evidence'][0]['quote'] = '@b999'
        report, _ = self.simulate([a, b], [selection, audit, final])
        self.assertEqual(list(report['sector_errors']), ['memory'])
        self.assertEqual([x['sector'] for x in report['issues']], ['components'])
        self.assertEqual(report['audit_recovery'][0]['status'], 'partial')

    def test_live_preview_discard_echo_is_not_a_sector_failure(self):
        a = article('ai_cloud')
        for with_sibling in [False, True]:
            rows = [a] + ([article('ai_cloud', 2)] if with_sibling else [])
            selection = output(['ai_cloud'], rows)
            selection['issues'][0]['evidence'][0]['quote'] = '@b999'
            audit = copy.deepcopy(selection)
            audit['repair_resolutions'] = [{'ref': 'repair-1', 'action': 'discarded', 'reason': 'unsupported'}]
            report, _ = self.simulate(rows, [selection, audit])
            self.assertFalse(report['sector_errors'])
            self.assertEqual([i['article_ids'] for i in report['issues']], [[r.id] for r in rows[1:]])
            self.assertEqual(report['model_attempts'], 2)
            self.assertIn('discarded_draft_repeated', [x['reason'] for x in report['filtered_issues']])

    def test_headline_labels_are_exact_and_never_substitute_for_body(self):
        a = article('ai_cloud')
        a.text = ''
        a.evidence_scope = 'headline'
        raw = output(['ai_cloud'], [a])
        raw['issues'][0]['evidence'][0]['quote'] = '@title'
        report, http = self.simulate([a], [raw, raw])
        self.assertEqual(report['issues'][0]['label'], '제목만 확인')
        self.assertNotIn('매출 증가', str(report['issues'][0]['summary']))
        for call in http.json.call_args_list:
            data = json.loads(call.args[2]['contents'][0]['parts'][0]['text'])
            self.assertEqual(data['articles'][0]['quote_labels'], ['@title'])

    def test_dec13_power_wrong_sector_is_not_an_unanchored_repair(self):
        sectors = ['power', 'batteries']
        a, b = article('power'), article('batteries')
        selection = output(sectors, [a, b])
        selection['issues'][0]['evidence'][0]['article_id'] = b.id
        selection['sector_reviews'][0]['relevant_ids'] = []
        report, http = self.simulate([a, b], [selection, output(sectors, [b])], 'power')
        self.assertFalse(report['sector_errors'])
        self.assertEqual([x['sector'] for x in report['issues']], ['batteries'])
        self.assertEqual(report['filtered_issues'][0]['reason'], 'no_eligible_source')
        self.assertEqual(http.json.call_count, 2)

    def test_failed_reserve_quote_rechecked_even_with_good_sibling(self):
        a, b = article('beauty', 0), article('beauty', 1)
        audit = output(['beauty'], [a, b])
        selection = copy.deepcopy(audit)
        selection['issues'].pop()
        audit['issues'][1]['evidence'][0]['quote'] = 'bad'
        report, _ = self.simulate([a, b], [selection, audit, corrected(b)], 'consumer')
        self.assertEqual(report['sector_errors'], {})
        self.assertCountEqual([issue['article_ids'] for issue in report['issues']], [[a.id], [b.id]])
        self.assertEqual(report['audit_recovery'][0]['verified'], 1)

    def test_ambiguous_refs_and_discarded_claims_cannot_pass(self):
        a = article('memory')
        for defect in ['duplicate', 'wrong_sector', 'discard_with_claim', 'wrong_type', 'missing']:
            response = corrected(a)
            row = response['repair_resolutions'][0]
            if defect == 'duplicate':
                response['repair_resolutions'].append(row)
            elif defect == 'wrong_sector':
                response['issues'][0]['sector'] = 'ai_cloud'
            elif defect == 'discard_with_claim':
                row.update(action='discarded', reason='unsupported')
            elif defect == 'wrong_type':
                response['issues'][0]['repair_ref'] = []
            else:
                response.pop('repair_resolutions')
            invalid, _ = isolate_repairs(response, [{'ref': 'repair-1', 'sector': 'memory'}])
            self.assertEqual(invalid, ['repair-1'])
            self.assertEqual(response['issues'], [])
            self.assertEqual(response['repair_resolutions'], [])

    def test_gemini_transient_budget_does_not_retry_quota_or_auth(self):
        a = article('memory')
        response = output(['memory'], [a])
        report, _ = self.simulate([a], [ServiceError('HTTP 500'), ServiceError('네트워크 연결 또는 응답 시간 초과'),
                                          response, response])
        self.assertFalse(report['sector_errors'])
        self.assertEqual(report['model_retries'], 2)
        for code in (403, 429):
            report, _ = self.simulate([a], [ServiceError(f'HTTP {code}')])
            self.assertEqual(report['model_attempts'], 1)
            self.assertIn('memory', report['sector_errors'])
