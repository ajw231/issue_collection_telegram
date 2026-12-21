from datetime import datetime, timedelta
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from briefing import dispatch
from briefing.core import KST, window_for
from briefing.services import Http, ServiceError
from test_contextual import article, provider, result


NOW = datetime(2026, 12, 14, 20, 43, tzinfo=KST)


class DispatchTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.root = Path(self.folder.name)
        env = {k: 'fake-' + topic for topic, k in dispatch.TOKENS.items()}
        env.update(TELEGRAM_CHAT_ID='123', GEMINI_API_KEY='fake-key', STATE_COMMIT_ENABLED='false')
        self.enterContext(patch.dict(os.environ, env))
        self.enterContext(patch('sys.stdout', new_callable=io.StringIO))
        self.enterContext(patch('briefing.services.time.sleep'))
        self.enterContext(patch('briefing.dispatch.collect_filings', return_value=([], [])))

    def test_pinned_schedule_crossing_day_and_delays(self):
        for hour, topics in ((8, ('ai', 'power')), (19, ('consumer',)), (20, ('ai', 'power'))):
            cron = f'0 {(hour-9)%24} * * *'
            end = NOW.replace(hour=hour, minute=0)
            created = end + timedelta(minutes=108)
            with patch.dict(os.environ, BRIEFING_CRON=cron, BRIEFING_CREATED_AT=created.isoformat()):
                plan = dispatch.run_plan('scheduled', 'all', NOW + timedelta(days=5))
            self.assertEqual(plan, (topics, end))
            for topic in topics:
                cfg, _ = dispatch.settings(topic)
                start, cutoff = window_for(plan[1], cfg['window'], cfg['cutoff_hour'])
                self.assertEqual(cutoff, end)
                self.assertEqual(end-start, timedelta(hours=24 if topic == 'consumer' else 12))
                self.assertEqual(window_for(start, cfg['window'], cfg['cutoff_hour'])[1], start)

    def test_actual_preview_all_three_no_issue_cap_or_minimum(self):
        for topic, sector, count in [('ai', 'memory', 9), ('power', 'generation', 1), ('consumer', 'entertainment', 0)]:
            cfg, sources = dispatch.settings(topic)
            rows = [article(sector, i) for i in range(max(1, count))]
            coverage = [dict(id=s['id'], name=s['name'], status='ok') for s in sources]
            raw = result(['memory'], [])
            raw['reviewed_sectors'] = [sector]
            raw['sector_reviews'] = [dict(sector=sector, relevant_ids=[a.id for a in rows[:count]], reason='few_relevant')]
            for i, a in enumerate(rows[:count]):
                raw['issues'].append({'sector':sector, 'title_ko':f'{i}사 공급계약 체결',
                    'summary_ko':[f'{i}사가 신규 공급계약을 발표했다.'], 'importance':3,
                    'event_type':'company', 'policy_stage':'not_policy', 'scope_quote':'@e1',
                    'comparison':'single', 'evidence':[{'article_id':a.id, 'quote':'@b1', 'origin_group':'one'}]})
            http = Mock()
            http.json.side_effect = [provider(raw), provider(raw)]
            with patch('briefing.__main__.collect', return_value=(rows, coverage)), \
                    patch('briefing.__main__.enrich', side_effect=lambda rows,*a: rows), \
                    patch('briefing.pipeline.collect_corroboration', return_value=([],[])), \
                    patch('briefing.dispatch.Telegram') as bot:
                status = dispatch.run_topic('preview', topic, NOW, http, set(), self.root)
            self.assertEqual(status, 0)
            bot.assert_not_called()
            report = json.loads((self.root/'output'/topic/'report.json').read_text(encoding='utf-8'))
            self.assertEqual(len(report['issues']), count)
            self.assertNotIn('coverage_targets', report)
            self.assertEqual(http.json.call_count, 2 if count else 1)
            for call in http.json.call_args_list:
                prompt = json.loads(call.args[2]['contents'][0]['parts'][0]['text'])
                self.assertIn(cfg['sectors'][sector]['scenario'], prompt['sectors'][sector]['scope'])
                self.assertIn('No quota', prompt['task'])
                for key in ('max_issues','per_sector','target_per_sector'):
                    self.assertNotIn(key, prompt)
                self.assertNotIn('3-5', prompt['task'])

    def test_isolated_delivery_and_idempotent_rerun(self):
        sent = []
        http = Mock()
        def respond(url, domains, payload):
            if url.endswith('/sendMessage'):
                sent.append((url, payload['chat_id'],payload['text']))
            return {'ok':True, 'result':{}}
        http.json.side_effect = respond
        def report(cfg, sources, now, http, journal):
            start, end = window_for(now, cfg['window'], cfg['cutoff_hour'])
            return dict(start=start.isoformat(), end=end.isoformat(), sector_errors={}, issues=[],
                        model_attempts=0, coverage=[])
        with patch('briefing.dispatch.build', side_effect=report):
            for _ in range(2):
                for topic in dispatch.TOPICS:
                    self.assertEqual(dispatch.run_topic('scheduled', topic, NOW, http, set(), self.root), 0)
        self.assertEqual(len(sent), 3)
        for topic, (url, chat, message) in zip(dispatch.TOPICS, sent):
            self.assertIn('fake-' + topic + '/', url)
            self.assertEqual(chat, '123')
            self.assertIn(dispatch.TOPICS[topic][0], message)
        with patch.dict(os.environ, POWER_BOT_TOKEN=''):
            with self.assertRaises(ServiceError):
                dispatch.client(http, 'power')

    def test_failed_token_does_not_cancel_sibling(self):
        with patch.dict(os.environ, BRIEFING_CRON='0 23 * * *', BRIEFING_CREATED_AT=NOW.isoformat()), \
                patch('briefing.dispatch.run_topic', side_effect=[ServiceError('missing token'), 0]) as run, \
                patch('sys.stderr', new_callable=io.StringIO):
            self.assertEqual(dispatch.main(['scheduled']), 1)
        self.assertEqual([c.args[1] for c in run.call_args_list], ['ai', 'power'])

    def test_check_is_read_only_and_checks_every_bot(self):
        http = Mock()
        http.json.side_effect = [{'ok': True, 'result': {'is_bot': True}},
                                 {'ok': True, 'result': {'id': 123}}] * 3
        for topic in dispatch.TOPICS:
            self.assertEqual(dispatch.run_topic('check', topic, NOW, http, set(), self.root), 0)
        self.assertEqual([c.args[0].split('/')[-1] for c in http.json.call_args_list],
                         ['getMe', 'getChat'] * 3)
        self.assertFalse(list(self.root.iterdir()))

    def test_same_schedule_repairs_only_its_failed_sector_once(self):
        calls = []
        def build(cfg, sources, now, http, journal):
            calls.append((list(cfg['sectors']), cfg.get('exclude_same_window')))
            start, end = window_for(now, cfg['window'], cfg['cutoff_hour'])
            return dict(start=start.isoformat(), end=end.isoformat(), issues=[], coverage=[],
                        model_attempts=0, sector_errors={'generation': 'failed'} if len(calls) == 1 else {})
        with patch('briefing.dispatch.build', side_effect=build), patch('briefing.dispatch.client') as client:
            for expected in (1, 0, 0):
                self.assertEqual(dispatch.run_topic('scheduled', 'power', NOW, Mock(), set(), self.root), expected)
        self.assertEqual(calls, [(['power', 'generation', 'batteries'], None), (['generation'], True)])
        self.assertEqual(client.return_value.send.call_count, 2)
        self.assertIn('보충', client.return_value.send.call_args.args[1])

    def test_ready_can_be_regenerated_but_ambiguous_or_sent_cannot(self):
        journal = dispatch.Journal(self.root / 'journal.json')
        journal.prepare('key', ['old'])
        record = journal.prepare('key', ['new', 'next'])
        self.assertEqual(record['parts'], ['ready', 'ready'])
        for status in ('pending', 'sent'):
            record['parts'][0] = status
            with self.assertRaises(ServiceError):
                journal.prepare('key', ['different'])

    def test_cache_reuses_only_public_get_requests(self):
        client = Http(public_cache={})
        with patch.object(client, '_fetch', return_value=(b'{}','https://example.com','utf-8')) as fetch:
            for _ in range(2):
                client.fetch('https://example.com', ['example.com'])
                client.fetch('https://example.com', ['example.com'], payload={'a':1})
            self.assertEqual(fetch.call_count, 3)
