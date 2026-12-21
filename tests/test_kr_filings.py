from datetime import datetime, timedelta
from unittest import TestCase
from unittest.mock import Mock, patch

from briefing.core import KST
from briefing.kr_filings import collect_kr


START = datetime(2026, 12, 21, 8, tzinfo=KST)
END = START + timedelta(hours=12)
CFG = {'sectors': {
    'memory': {'leaders': [['삼성전자'], ['SK하이닉스', 'SK hynix']]},
    'compute_foundry': {'leaders': [['삼성전자']]},
    'power': {'leaders': [['LS ELECTRIC', 'LS일렉트릭']]},
    'entertainment': {'leaders': [['JYP엔터테인먼트']]},
    'ai_cloud': {'leaders': [['네이버']]},
    'retail': {'leaders': [['F&F']]},
}}


def row(n, issuer, time='15:37', date='2026.12.21'):
    # A receipt number can predate the actual public filing time.
    ref = f'20261217{n:06d}'
    return f'''<tr><td>{time}</td><td><span>유</span><a href="#company">{issuer}</a></td>
    <td><a href="/dsaf001/main.do?rcpNo={ref}" id="r_{ref}">
    <span>[기재정정]</span>단일판매ㆍ공급계약체결</a></td>
    <td>삼성전자</td><td>{date}</td><td></td></tr>'''


def page(*rows):
    return ('<table>' + ''.join(rows) + '</table>').encode(), 'https://dart.fss.or.kr/', 'utf-8'


class KoreanDisclosureTests(TestCase):
    def collect(self, *pages, start=START, end=END):
        self.http = Mock(public_cache={})
        self.http.fetch.side_effect = pages
        with patch('briefing.kr_filings.time.sleep'):
            return collect_kr(CFG, start, end, self.http)

    def test_attachment_date_does_not_override_daily_publication_time(self):
        rows, stats = self.collect(page(row(1, '삼성전자'), row(2, 'LS ELECTRIC', date='2026.12.14')))
        self.assertEqual(stats['status'], 'ok')
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(r.published_at.startswith('2026-12-21') for r in rows))

    def test_original_receipt_time_exact_names_and_correction(self):
        rows, stats = self.collect(page(
            row(1, '삼성전자', '20:00'), row(2, '삼성전자서비스'),
            row(3, '(주)삼성전자', '08:00'), row(4, 'SK하이닉스', '07:59')))
        self.assertEqual((stats['status'], stats['matched'], stats['examined']), ('ok', 1, 4))
        item, = rows
        self.assertEqual(item.url, 'https://dart.fss.or.kr/dsaf001/main.do?rcpNo=20261217000003')
        self.assertEqual(item.published_at, START.isoformat())
        self.assertIn('[기재정정]', item.title)
        self.assertEqual(item.text, '')
        self.assertEqual(item.evidence_scope, 'headline')
        self.assertEqual(item.discovery, {'memory': ['filing'], 'compute_foundry': ['filing']})

    def test_aliases_and_duplicate_receipt(self):
        rows, stats = self.collect(page(*[row(i, s) for i, s in enumerate(
            ['SK하이닉스', 'NAVER', 'JYP Ent.', 'LS일렉트릭', 'LS ELECTRIC', 'F&amp;F'])],
            row(2, 'JYP Ent.')))
        self.assertEqual(stats['matched'], 6)
        self.assertEqual(len({i.id for i in rows}), 6)
        self.assertEqual([i.sectors[0] for i in rows],
                         ['memory', 'ai_cloud', 'entertainment', 'power', 'power', 'retail'])

    def test_page_through_and_stop_on_old_rows(self):
        rows, stats = self.collect(page(*[row(i, '기타기업') for i in range(100)]),
                                   page(row(100, '네이버'), row(101, 'SK하이닉스', '07:00')))
        self.assertEqual(stats['status'], 'ok')
        self.assertEqual(len(rows), 1)
        self.assertIn('currentPage=2', self.http.fetch.call_args.args[0])
        self.assertIn('selectDate=20261221', self.http.fetch.call_args.args[0])

    def test_repeated_page_bad_data_and_network_are_not_false_empty(self):
        full = page(*[row(i, '기타기업') for i in range(100)])
        for pages, status in [((full, full), 'partial'), ((RuntimeError('failure'),), 'failed'),
                              ((page('service unavailable'),), 'failed'),
                              ((page(row(1, '네이버', date='2026.12.20')),), 'failed'),
                              ((page(row(2, '네이버', '25:61')),), 'failed')]:
            with self.subTest(status=status):
                rows, stats = self.collect(*pages)
                self.assertEqual((rows, stats['status']), ([], status))
                self.assertTrue(stats['warnings'])

    def test_midnight_and_empty_day(self):
        start = START - timedelta(hours=12)
        rows, stats = self.collect(page('<tr><td colspan="6">조회된 공시가 없습니다.</td></tr>'),
                                   page(row(100, '네이버', '07:58')), start=start, end=START)
        self.assertEqual((stats['status'], len(rows), stats['pages']), ('ok', 1, 2))
        self.assertIn('selectDate=20261220', self.http.fetch.call_args_list[0].args[0])
        self.assertIn('selectDate=20261221', self.http.fetch.call_args_list[1].args[0])
