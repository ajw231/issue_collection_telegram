from datetime import datetime, timedelta
import os
import unittest
from unittest.mock import Mock, patch

from briefing.core import KST
from briefing.services import ServiceError
from briefing.us_filings import collect_us, DIRECTORY


START = datetime(2026, 12, 21, 8, tzinfo=KST)
END = START + timedelta(hours=12)
CONFIG = {'sectors': {'ai_cloud': {'leaders': [['Alphabet', 'Google Cloud'], ['private']]},
                      'compute_foundry': {'leaders': [['Alphabet']]}}}
DIRECTORY_SAMPLE = {'1': {'ticker': 'GOOGL', 'cik_str': 1652044}}


def submission(forms, dates=None):
    return {'cik': '0001652044', 'tickers': ['GOOG', 'GOOGL'], 'filings': {'recent': {
        'form': forms, 'items': ['2.02,9.01'] * len(forms),
        'accessionNumber': [f'0001652044-26-{i:06d}' for i in range(len(forms))],
        'primaryDocument': ['goog.htm'] * len(forms),
        'acceptanceDateTime': dates or ['2026-12-20T23:00:01Z'] * len(forms),
    }}}


class EdgarTests(unittest.TestCase):
    def setUp(self):
        self.sleep = self.enterContext(patch('briefing.us_filings.time.sleep'))
        self.http = Mock(public_cache={})

    def collect(self, response):
        self.http.json.side_effect = [DIRECTORY_SAMPLE, response]
        return collect_us(CONFIG, START, END, self.http)

    def test_kst_acceptance_window_and_duplicate_leader(self):
        dates = ['2026-12-20T22:59:59Z', '2026-12-20T23:00:00.000Z', '2026-12-21T11:00:00Z',
                 '2026-12-21T08:00:00', '2026-12-21T06:59:59-04:00']
        rows, diag = self.collect(submission(['8-K'] * 5, dates))
        self.assertEqual((diag['matched'], diag['invalid'], diag['checked'], diag['status']), (2, 1, 1, 'partial'))
        self.assertEqual(rows[0].published_at, START.isoformat())
        self.assertEqual(rows[0].title, 'Alphabet | 8-K 실적·재무 상태')
        self.assertEqual(rows[0].url, 'https://www.sec.gov/Archives/edgar/data/1652044/000165204426000001/goog.htm')
        self.assertEqual(rows[0].discovery, {'ai_cloud': ['filing'], 'compute_foundry': ['filing']})
        self.assertEqual((rows[0].source_id, rows[0].kind, rows[0].text, rows[0].evidence_scope),
                         ('sec', 'official', '', 'headline'))
        self.assertEqual(self.http.json.call_args_list[0].args[0], DIRECTORY)
        self.assertEqual(self.http.json.call_args.args[0], 'https://data.sec.gov/submissions/CIK0001652044.json')

    def test_amendments_and_safe_document_fallback(self):
        data = submission(['4', '144', '10-Q/A', '6-K', '20-F', '8-K', '10-K'])
        recent = data['filings']['recent']
        recent['primaryDocument'][2] = 'https://wrong.invalid/bad.htm'
        recent['accessionNumber'][3] = 'bad/../accession'
        recent['items'][5] = '1.01,9.01,7.01'
        rows, diag = self.collect(data)
        self.assertEqual(diag['matched'], 4)
        self.assertEqual(diag['invalid'], 1)
        self.assertTrue(rows[0].url.endswith('0001652044-26-000002-index.html'))
        self.assertIn('10-Q/A 정정', rows[0].title)
        self.assertIn('중요 계약 체결, 공정공시', rows[2].title)
        self.assertTrue(all('wrong.invalid' not in a.url for a in rows))

    def test_one_run_cache_and_declared_client(self):
        contact = 'Test Research contact@example.org'
        with patch.dict(os.environ, SEC_USER_AGENT=contact):
            rows, diag = self.collect(submission(['10-K', '10-Q']))
            second, _ = collect_us(CONFIG, START, END, self.http)
        self.assertEqual(diag['status'], 'ok')
        self.assertEqual(rows, second)
        self.assertNotIn(contact, str(diag) + str(self.http.public_cache))
        self.assertEqual(self.http.json.call_count, 2)
        self.assertEqual(self.sleep.call_count, 2)
        for request in self.http.json.call_args_list:
            self.assertEqual(request.kwargs['headers']['User-Agent'], contact)

    def test_inconsistent_identifier_fails_closed(self):
        data = submission(['8-K'])
        data['tickers'] = ['OTHER']
        rows, diag = self.collect(data)
        self.assertFalse(rows)
        self.assertEqual(diag['status'], 'failed')

    def test_restriction_stops_further_requests(self):
        cfg = {'sectors': {'memory': {'leaders': [['Alphabet'], ['Micron']]}}}
        self.http.json.side_effect = [{**DIRECTORY_SAMPLE, '2': {'ticker': 'MU', 'cik_str': 723125}},
                                      ServiceError('HTTP 429')]
        rows, diag = collect_us(cfg, START, END, self.http)
        self.assertEqual(self.http.json.call_count, 2)
        self.assertFalse(rows)
        self.assertEqual(diag['reason'], 'access_limited')

    def test_unmapped_issuers_do_not_trigger_network(self):
        cfg = {'sectors': {'ai_cloud': {'leaders': [['Unknown', 'Amazon']]}}}
        rows, diag = collect_us(cfg, START, END, self.http)
        self.assertFalse(rows)
        self.assertEqual(diag['companies'], 0)
        self.http.json.assert_not_called()

    def test_bad_directory_is_not_a_quiet_day(self):
        self.http.json.side_effect = ServiceError('HTTP 503')
        rows, diag = collect_us(CONFIG, START, END, self.http)
        self.assertFalse(rows)
        self.assertEqual(diag['status'], 'failed')

    def test_directory_403_stops_requests_for_other_topics(self):
        self.http.json.side_effect = ServiceError('HTTP 403')
        for _ in range(3):
            rows, diag = collect_us(CONFIG, START, END, self.http)
            self.assertEqual((rows, diag['reason'], diag['http_status']), ([], 'access_limited', 403))
        self.http.json.assert_called_once()
