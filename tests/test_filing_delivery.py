from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import io
import json
import os
import unittest
from unittest.mock import Mock, patch

from briefing import dispatch
from briefing.core import Article, KST, choose_review_candidates, digest
from briefing.edition import deduplicate, render
from briefing.filings import collect_filings, append_filings
from briefing.recall import finish_news, screen
from test_contextual import article


END = datetime(2026, 12, 18, 20, tzinfo=KST)
START = END - timedelta(hours=12)


def filing(number=1, subject='단일판매ㆍ공급계약체결'):
    link = f'https://dart.fss.or.kr/dsaf001/main.do?rcpNo=20261218{number:06d}'
    return Article(digest(link), 'dart', 'DART', '국내', 'official', '효성중공업 | ' + subject,
                   link, START.isoformat(), '', 'headline', ['power'], 'dart', {'power': ['filing']})


def report():
    return dict(topic='power', start=START.isoformat(), end=END.isoformat(), issues=[],
                sector_errors={}, model_attempts=0, coverage=[])


class IndependentFilingTests(unittest.TestCase):
    def setUp(self):
        self.cfg, self.sources = dispatch.settings('power')
        self.enterContext(patch('sys.stdout', new_callable=io.StringIO))

    def test_distinct_receipts_corrections_and_routine_notices(self):
        r = report()
        notices = [filing(), filing(2), filing(3, '[기재정정]공급계약체결'), filing(4, '주주총회소집공고')]
        append_filings(r, self.cfg, notices, [], {})
        r['issues'] = deduplicate(r['issues'])
        self.assertEqual(len(r['issues']), 3)
        self.assertEqual(r['filings']['decisions'][-1]['decision'], 'routine_notice')
        text = '\n'.join(render(r, self.cfg))
        self.assertIn('12/18 08:00 게시', text)
        self.assertIn('기재정정', text)
        self.assertNotIn('소집공고', text)
        for item in notices[:3]:
            self.assertEqual(text.count(item.url), 1)

    def test_us_unavailable_korean_filing_still_in_window_and_renderable(self):
        stale = filing(2)
        stale.published_at = END.isoformat()
        with patch('briefing.filings.details', return_value={}), \
             patch('briefing.filings.collect_kr', return_value=([filing(), filing(), stale],
                   dict(id='dart', name='DART', status='ok', matched=3))), \
             patch('briefing.filings.collect_us', side_effect=RuntimeError('sensitive')):
            docs, health = collect_filings(self.cfg, START, END, Mock())
        self.assertEqual(len(docs), 1)
        self.assertNotIn('sensitive', str(health))
        r = report()
        append_filings(r, self.cfg, docs, health, {})
        text = '\n'.join(render(r, self.cfg))
        self.assertIn('SEC EDGAR 공시 조회 실패', text)
        self.assertIn('효성중공업', text)

    def test_same_document_linked_once_and_no_repeat_in_supplement(self):
        a = filing()
        r = report()
        r['issues'] = [dict(sources=[{'url': a.url}], article_ids=['news'], importance=3)]
        append_filings(r, self.cfg, [a], [], {})
        self.assertEqual(len(r['issues']), 1)
        self.assertIn(a.id, r['issues'][0]['article_ids'])
        r = report()
        append_filings(r, self.cfg, [a], [], {a.id})
        self.assertFalse(r['issues'])

    def test_ir_day_is_not_presented_as_acceptance_time(self):
        a = filing()
        a.origin = 'ir-vst'
        a.source_name = '기업 IR · 12/17 게시일'
        a.source_id = 'sec'
        a.title = 'Vistra | 8-K 수시보고서'
        r = report()
        append_filings(r, self.cfg, [a], [], {})
        text = '\n'.join(render(r, self.cfg))
        self.assertIn('12/17 게시일', text)
        self.assertNotIn('접수', text)

    def test_news_service_failure_keeps_filing_in_partial_preview(self):
        with TemporaryDirectory() as root, patch('briefing.dispatch.build', side_effect=RuntimeError('sensitive')), \
             patch('briefing.dispatch.collect_filings', return_value=([filing()], [])), \
             patch('briefing.dispatch.client') as client:
            self.assertEqual(dispatch.run_topic('preview', 'power', END, Mock(), set(), Path(root)), 1)
            client.assert_not_called()
            data = json.loads((Path(root)/'output'/'power'/'report.json').read_text(encoding='utf-8'))
            self.assertEqual(data['status'], 'partial')
            self.assertNotIn('sensitive', str(data))
            self.assertEqual(data['issues'][0]['article_ids'], [filing().id])

    def test_same_receipt_not_sent_twice_on_scheduled_retry(self):
        with TemporaryDirectory() as root, patch.dict(os.environ, STATE_COMMIT_ENABLED='false', TELEGRAM_CHAT_ID='123'), \
             patch('briefing.dispatch.client') as client, patch('briefing.__main__.time.sleep'), \
             patch('briefing.dispatch.collect_filings', return_value=([filing()], [])), \
             patch('briefing.dispatch.build', side_effect=lambda *args:report()):
            for _ in range(2):
                self.assertEqual(dispatch.run_topic('scheduled', 'power', END, Mock(), set(), Path(root)), 0)
            self.assertEqual(client.return_value.send.call_count, 1)


class Headlines(unittest.TestCase):
    def test_structural_priority_and_coverage_beyond_model_slots(self):
        cfg, sources = dispatch.settings('power')
        pool = [article('power', i, f'변압기 공급계약 {i}번째 체결') for i in range(45)]
        for a in pool:
            a.published_at = START.isoformat()
        pool[-1].title = '미 상원, 송전망 인허가 단축 법안 통과'
        scores = screen(pool, cfg)
        cfg['news_scores'] = scores
        chosen = choose_review_candidates(pool, 'power', cfg)
        self.assertEqual(chosen[0].id, pool[-1].id)
        r = report()
        r['rejected_candidates'] = [dict(sector='power', ref='repair-1', known_article_ids=[pool[0].id],
                                          title_ko='근거 없는 요약')]
        finish_news(r, pool, cfg, sources, scores, START, END)
        self.assertEqual(len(r['issues']), 45)
        self.assertTrue(all(not i['summary'] for i in r['issues']))
        text = '\n'.join(render(r, cfg))
        self.assertNotIn('근거 없는 요약', text)
        self.assertLess(text.index('법안 통과'), text.index('공급계약'))

    def test_no_untrusted_link_duplicate_or_unrelated_verified_news(self):
        cfg, sources = dispatch.settings('ai')
        a = article('memory', 1, 'TV용 LCD 패널 판매 30% 증가')
        b = article('memory', 2, 'Micron DRAM shipments rise 20%')
        c = article('memory', 3, 'HBM 출하량 60% 증가')
        c.url = 'https://forged.example/3'
        pool = [a, b, c]
        for row in pool:
            row.published_at = START.isoformat()
        r = report()
        r['issues'] = [dict(article_ids=[row.id], sector='memory', importance=3) for row in (a, b)]
        finish_news(r, pool, cfg, sources, screen(pool, cfg), START, END)
        self.assertEqual([i['article_ids'] for i in r['issues']], [[b.id]])

    def test_body_enrichment_and_corroboration_update_both_priority_indexes(self):
        from briefing.__main__ import build
        cfg, sources = dispatch.settings('power')
        a = article('power', 9, '변압기 공급계약 체결')
        a.published_at = START.isoformat()
        model = Mock(model="test", calls=0, attempts=0, retries=0, responses=[], usage=[], review_diagnostics={})

        def enrich_body(rows, *args):
            self.assertEqual(len(rows), 1)
            rows[0].id = 'after-body'
            return rows

        def audit(config, sources, start, end, http, pool, articles, coverage, result, model):
            self.assertEqual(config['news_scores']['power'], {'after-body': 4})
            pool[0].id = 'after-crosscheck'

        with patch('briefing.__main__.collect', return_value=([a], [])), \
             patch('briefing.__main__.enrich', side_effect=enrich_body), \
             patch('briefing.__main__.Gemini', return_value=model), \
             patch('briefing.__main__.build_groups', side_effect=audit):
            result = build(cfg, sources, END, Mock(), Mock(data={'articles': {}}))
            self.assertEqual(result['issues'][0]['article_ids'], ['after-crosscheck'])
            a.id = 'new-feed-id'
            result = build(cfg, sources, END, Mock(), Mock(data={'articles': {'after-crosscheck': START.isoformat()}}))
            self.assertEqual(result['issues'], [])

    def test_stale_index_entry_cannot_cancel_other_headlines(self):
        cfg, sources = dispatch.settings('power')
        a = article('power', 9, '변압기 공급계약 체결')
        a.published_at = START.isoformat()
        scores = screen([a], cfg)
        scores['power']['old-feed-id'] = 4
        r = report()
        finish_news(r, [a], cfg, sources, scores, START, END)
        self.assertEqual(r['issues'][0]['article_ids'], [a.id])
        self.assertIn('missing_candidate', [d['outcome'] for d in r['headline_review']['decisions']])
