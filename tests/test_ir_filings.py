from datetime import datetime, timedelta
import unittest
from unittest.mock import Mock, patch

from briefing.core import KST, digest
from briefing.ir_filings import FEEDS, collect_ir
from briefing.services import ServiceError
from briefing.us_filings import collect_us


START = datetime(2026, 12, 18, 8, tzinfo=KST)
END = START + timedelta(hours=12)
DATE = 'Thu, 17 Dec 26 00:00:00 -0500'
CONFIG = {'sectors': {'compute_foundry': {'leaders': [['NVIDIA'], ['AMD']]}}}
Q4 = 'https://investor.nvidia.com/financial-info/sec-filings/sec-filings-details/default.aspx?FilingId=1'
EQ = 'https://ir.amd.com/financial-information/sec-filings/content/0000002488-26-000001/0000002488-26-000001.pdf'


def feed(title, link, date=DATE):
    item = f'<item><title><![CDATA[{title}]]></title><link>{link}</link><pubDate>{date}</pubDate></item>'
    return f'<rss><channel>{item}{item}</channel></rss>'.encode()


class IssuerFeedTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch('briefing.us_filings.time.sleep'))
        self.http = Mock(public_cache={})

    def test_403_fallback_keeps_incomplete_coverage_and_date_only(self):
        self.http.json.side_effect = ServiceError('HTTP 403')
        def response(url, domains, timeout):
            self.assertEqual(timeout, 6)
            if url == FEEDS['NVIDIA']:
                return feed('NVIDIA Corporation - 10-Q - Quarterly report', Q4), url, 'utf-8'
            return feed('8-K/A - Current report', 'https://ir.amd.com' + EQ), url, 'utf-8'
        self.http.fetch.side_effect = response
        rows, diag = collect_us(CONFIG, START, END, self.http)
        self.assertEqual((diag['status'], diag['http_status'], diag['matched']), ('partial', 403, 2))
        self.assertEqual(diag['ir']['checked'], 2)
        self.assertEqual(rows[0].title, 'NVIDIA | 10-Q 분기보고서')
        self.assertEqual(rows[0].source_name, '기업 IR · 12/17 게시일')
        self.assertEqual(rows[0].origin, 'ir-nvda')
        self.assertEqual(rows[0].published_at, '2026-12-18T14:00:00+09:00')
        self.assertEqual(rows[1].url, EQ)
        self.assertEqual(rows[1].id, digest('sec:0000002488-26-000001'))
        self.assertEqual(rows[1].title, 'AMD | 8-K/A 정정 수시보고서')

    def test_ordinary_ownership_forms_ignored_and_primary_issuer_skipped(self):
        self.http.fetch.return_value = feed('NVIDIA Corporation - 4 - Statement of Changes', Q4), FEEDS['NVIDIA'], 'utf-8'
        rows, diag = collect_ir(CONFIG, START, END, self.http, checked={'AMD'})
        self.assertEqual(rows, [])
        self.assertEqual((diag['checked'], diag['companies']), (1, 1))
        self.http.fetch.assert_called_once()

    def test_issuer_day_end_is_end_exclusive_and_cross_origin_rejected(self):
        cutoff = START.replace(hour=14)
        self.http.fetch.return_value = feed('8-K - Report', Q4), FEEDS['NVIDIA'], 'utf-8'
        self.assertEqual(collect_ir(CONFIG, START, cutoff, self.http, {'AMD'})[0], [])
        self.assertEqual(len(collect_ir(CONFIG, cutoff, END, self.http, {'AMD'})[0]), 1)
        self.http.fetch.return_value = feed('8-K - Report', 'https://wrong.invalid/report'), FEEDS['NVIDIA'], 'utf-8'
        rows, diag = collect_ir(CONFIG, START, END, self.http, {'AMD'})
        self.assertFalse(rows)
        self.assertEqual(diag['invalid'], 2)

    def test_broken_feeds_cannot_clear_primary_error(self):
        self.http.json.side_effect = ServiceError('HTTP 403')
        self.http.fetch.side_effect = ServiceError('HTTP 504')
        rows, diag = collect_us(CONFIG, START, END, self.http)
        self.assertEqual(rows, [])
        self.assertEqual(diag['status'], 'failed')
        self.assertEqual(diag['ir']['failed'], ['NVDA', 'AMD'])

    def test_alternate_issuer_formats_and_missing_time(self):
        from briefing.ir_filings import _parse
        link = 'https://investor.enphase.com/sec-filings/sec-filing/8-k/0001234567-26-000001'
        for date in ['Dec 17, 2026', 'December 17, 2026', '12/17/26', 'Thu, 17 Dec 2026 18:50:58 -0500']:
            items, errors = _parse(feed('8-K: Current report', link, date), 'Enphase Energy', ['ess'], START, END)
            self.assertEqual((len(items), errors), (1, 0))
            self.assertEqual(items[0].id, digest('sec:0001234567-26-000001'))
            self.assertIn('T08:50:58' if ':' in date else 'T14:00:00', items[0].published_at)
