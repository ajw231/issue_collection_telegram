import copy
import io
import json
import os
import unittest
from unittest.mock import patch, Mock

from briefing.__main__ import build, Journal
from briefing.core import validate_issues
from briefing.model_response import sector_review_rows
from briefing.services import Gemini, Http, ServiceError
from test_contextual import article, result, provider, CONFIG, SOURCES, NOW, ROOT


def decision(sector, rows, *, discard=False, bad=False):
    payload = result([sector], [] if discard else rows)
    for index, row in enumerate(payload['issues'], 1):
        row['repair_ref'] = f'repair-{index}'
        if bad:
            row['evidence'][0]['quote'] = 'An invented sentence nowhere in the source'
    payload['repair_resolutions'] = [
        {'ref': f'repair-{index}', 'action': 'discarded' if discard else 'corrected',
         'reason': 'unsupported' if discard else 'corrected'} for index in range(1, len(rows) + 1)]
    return payload


class RecoveryTests(unittest.TestCase):
    def test_review_validation_isolated_by_sector_and_field(self):
        a, b = article('memory'), article('power')
        rows = [{'sector': 'power', 'reason': 'few_relevant', 'relevant_ids': [b.id, a.id, 'invented', None]},
                {'sector': 'power', 'reason': [], 'relevant_ids': {}}, None, {'sector': 'extra'}]
        reviews, warnings = sector_review_rows(rows, ['memory', 'power'], [a, b])
        self.assertEqual(reviews['power']['relevant_ids'], [b.id])
        self.assertEqual(reviews['memory']['relevant_ids'], [])
        self.assertEqual(warnings['memory'], ['missing_review'])
        self.assertIn('_unassigned', warnings)
        self.assertCountEqual(warnings['power'], ['invalid_reason', 'duplicate_review', 'unknown_article_id',
                                                  'ineligible_article_id', 'invalid_id_list'])

    def test_december_12_malformed_review_does_not_cancel_industry_audit(self):
        sectors = list(CONFIG['sectors'])[:6]
        rows = [article(s) for s in sectors]
        selection = result(sectors, rows)
        selection['sector_reviews'][0].update(reason='typo', relevant_ids=['unknown'])
        audit = result(sectors, rows)
        audit['sector_reviews'] = None
        report, _ = self.run_build(rows, [selection, audit])
        self.assertEqual(report['sector_errors'], {})
        self.assertEqual({i['sector'] for i in report['issues']}, set(sectors))
        self.assertEqual(report['model_attempts'], 2)
        self.assertEqual([w['stage'] for w in report['review_diagnostics']], ['selection', 'audit'])

    def test_review_retry_preserves_other_sectors_and_requires_audited_source(self):
        m, p = article('memory'), article('power')
        for mode in ('fixed', 'confirmed_empty', 'bad_id', 'http_error'):
            with self.subTest(mode=mode):
                raw = result(['memory', 'power'], [m])
                raw['sector_reviews'] = [r for r in raw['sector_reviews'] if r['sector'] == 'memory']
                ok = mode in ('fixed', 'confirmed_empty')
                retry = {'sector_reviews': [{'sector': 'power', 'reason': 'few_relevant',
                                             'relevant_ids': {'fixed': [p.id], 'bad_id': [m.id]}.get(mode, [])}]}
                if mode == 'http_error':
                    retry = ServiceError('HTTP 403')
                audit = result(['memory', 'power'] if ok else ['memory'], [m, p] if mode == 'fixed' else [m])
                report, http = self.run_build([m,p], [raw, retry, audit])
                self.assertEqual(set(report['sector_errors']), set() if ok else {'power'})
                self.assertEqual({i['sector'] for i in report['issues']}, {'memory','power'} if mode == 'fixed' else {'memory'})
                self.assertEqual(report['model_attempts'], 3)
                prompt = json.loads(http.json.call_args_list[1].args[2]['contents'][0]['parts'][0]['text'])
                self.assertEqual([a['id'] for a in prompt['articles']], [p.id])

    def test_missing_audit_for_existing_draft_requires_a_decision(self):
        m, p = article('memory'), article('power')
        sectors = ['memory', 'power']
        raw = result(sectors, [m, p])
        audit = result(sectors, [m])
        audit['sector_reviews'].pop()
        report, _ = self.run_build([m, p], [raw, audit, ServiceError('HTTP 403')])
        self.assertEqual(set(report['sector_errors']), {'power'})
        self.assertEqual([i['sector'] for i in report['issues']], ['memory'])

    def run_build(self, rows, outputs):
        coverage = [{'id': s['id'], 'name': s['name'], 'status': 'ok'} for s in SOURCES]
        http = Mock()
        http.json.side_effect = [x if isinstance(x, Exception) else provider(x) for x in outputs]
        journal = Mock(spec=Journal)
        journal.data = {'articles': {}}
        with patch('briefing.__main__.collect', return_value=(rows, coverage)), \
                patch('briefing.__main__.enrich', side_effect=lambda r, *args: r), \
                patch('briefing.pipeline.collect_corroboration', return_value=([], [])), \
                patch('briefing.services.time.sleep'), patch('sys.stdout', new_callable=io.StringIO), \
                patch.dict(os.environ, {'GEMINI_API_KEY': 'test'}):
            report = build(CONFIG, SOURCES, NOW, http, journal)
        return report, http

    def test_december_10_pattern_rechecks_only_unlinked_candidates_before_delivery(self):
        rows, outputs = [], []
        for fail, ok in [('ai_cloud', 'power'), ('food', 'retail')]:
            a, b = article(fail), article(ok)
            rows.extend([a, b])
            outputs.extend([ServiceError('HTTP 503'), result([fail, ok], [b]),
                            result([fail, ok], [a, b]), decision(fail, [a])])
        report, http = self.run_build(rows, outputs)
        self.assertEqual(report['sector_errors'], {})
        self.assertEqual([report[k] for k in ('model_calls', 'model_attempts', 'model_retries')], [6, 8, 2])
        self.assertCountEqual([i['article_ids'][0] for i in report['issues']], [a.id for a in rows])
        self.assertEqual([r['verified'] for r in report['audit_recovery']], [1, 1])
        for idx, target in [(3, 'ai_cloud'), (7, 'food')]:
            req = http.json.call_args_list[idx].args[2]
            payload = json.loads(req['contents'][0]['parts'][0]['text'])
            self.assertEqual(list(payload['sectors']), [target])
            self.assertEqual(len(payload['articles']), 1)

    def test_recovery_requires_valid_evidence_or_explicit_discard(self):
        a, b = article('memory'), article('power')
        for mode in ('bad_quote', 'discard', 'missing_decision', 'denied'):
            with self.subTest(mode=mode):
                response = decision('memory', [a], bad=mode == 'bad_quote', discard=mode == 'discard')
                if mode == 'missing_decision':
                    response['repair_resolutions'] = []
                if mode == 'denied':
                    response = ServiceError('HTTP 403')
                report, _ = self.run_build([a, b], [result(['memory', 'power'], [b]),
                    result(['memory', 'power'], [a, b]), response])
                self.assertEqual([i['sector'] for i in report['issues']], ['power'])
                self.assertEqual('memory' in report['sector_errors'], mode != 'discard')
                self.assertEqual(report['model_attempts'], 3)

    def test_december_11_three_bad_consumer_quotes_share_a_focused_retry(self):
        sectors = ['food', 'retail', 'travel']
        rows = [article(s, n) for n, s in enumerate(sectors)]
        selection = result(sectors, rows)
        for row in selection['issues']:
            row['evidence'][0]['quote'] = 'a paraphrase from the model'
        audit = copy.deepcopy(selection)
        audit['repair_resolutions'] = []
        for i, row in enumerate(audit['issues'], 1):
            ref = f'repair-{i}'
            row['repair_ref'] = ref
            audit['repair_resolutions'].append({'ref': ref, 'action': 'corrected', 'reason': 'corrected'})
        final = copy.deepcopy(audit)
        final['issues'][0]['evidence'][0]['quote'] = '@b1'
        final['issues'][0]['scope_quote'] = '@e1'
        final['issues'][1]['scope_quote'] = '@e1'
        final['issues'][1]['evidence'][0]['quote'] = '@b999'
        final['issues'].pop()
        final['repair_resolutions'][-1].update(action='discarded', reason='unsupported')
        industry = result(['memory'], [article('memory')])
        report, http = self.run_build([article('memory'), *rows], [
            industry, industry, ServiceError('HTTP 503'), selection, audit, final])
        self.assertEqual([report[k] for k in ('model_calls', 'model_attempts', 'model_retries')], [5, 6, 1])
        self.assertCountEqual([i['sector'] for i in report['issues']], ['memory', 'food'])
        self.assertEqual(set(report['sector_errors']), {'retail'})
        self.assertEqual({r['sector']: r['outcome'] for r in report['repair_results']},
                         {'food': 'corrected', 'retail': 'still_invalid', 'travel': 'discarded'})
        self.assertEqual(report['audit_recovery'][0]['unresolved'], ['retail'])
        payload = json.loads(http.json.call_args_list[-1].args[2]['contents'][0]['parts'][0]['text'])
        self.assertEqual({a['id'] for a in payload['articles']}, {a.id for a in rows})
        self.assertTrue(all(r['passage_labels_required'] for r in payload['rejected_drafts']))

    def test_citation_retry_rejects_cross_article_and_literal_guesses(self):
        original, other = article('food', 0), article('food', 1)
        client = Gemini(Http(), CONFIG)
        candidate = {'ref': 'repair-1', 'sector': 'food', 'known_article_ids': [original.id],
                     'passage_labels_required': True}
        for aid, quote, scope in [(other.id, '@b1', '@e1'), (original.id, original.text, '@e1'),
                                  (original.id, '@b1', '@e5'), (original.id, '@b1', original.text)]:
            with self.subTest(aid=aid, quote=quote, scope=scope):
                output = decision('food', [original])
                output['issues'][0]['evidence'][0].update(article_id=aid, quote=quote)
                output['issues'][0]['scope_quote'] = scope
                with patch.object(client, 'ask', return_value=output):
                    decoded = client.group_request([original, other], ['food'], CONFIG, 1,
                                                   drafts=[], rejected_drafts=[candidate])
                self.assertEqual(validate_issues(decoded, [original, other], 'food', CONFIG), ([], 1))

    def test_pointer_resolution_is_bound_to_the_cited_article_and_verified(self):
        a = article('batteries')
        raw = result(['batteries'], [a])
        raw['issues'][0]['scope_quote'] = '@e1'
        raw['issues'][0]['evidence'][0]['quote'] = '@b1'
        client = Gemini(Http(), CONFIG)
        for invalid in (None, 'missing', 'bad_ref'):
            p = copy.deepcopy(raw)
            if invalid == 'missing':
                p['issues'][0]['evidence'][0]['article_id'] = 'unknown'
            elif invalid == 'bad_ref':
                p['issues'][0]['evidence'][0]['quote'] = '@b999'
            with patch.object(client, 'ask', return_value=p):
                decoded = client.group_request([a], ['batteries'], CONFIG, 5)
            accepted, rejected = validate_issues(decoded, [a], 'batteries', CONFIG)
            self.assertEqual(rejected, int(bool(invalid)))
            if not invalid:
                self.assertEqual(accepted[0]['scope_quote'], a.text)
