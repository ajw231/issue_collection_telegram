from unittest import TestCase
from unittest.mock import Mock, patch

from briefing.dart_details import _summary, details
from briefing.edition import render
from briefing.dispatch import settings
from briefing.filings import append_filings
from test_filing_delivery import filing, report


def table(*rows):
    return ''.join('<tr><td>' + '</td><td>'.join(row) + '</td></tr>' for row in rows)


class DetailTests(TestCase):
    def setUp(self):
        self.enterContext(patch('briefing.dart_details.time.sleep'))
        self.http = Mock()
        self.viewer = b'viewDoc("20261218000001", "11713868", "0", "0", "0", "HTML", "");'

    def test_read_contract_from_same_receipt_and_keep_company_label(self):
        data = table(('- 체결계약명', '오피스 신축공사'), ('2. 계약내역', '계약금액(원)', '255,300,000,000'),
                     ('매출액대비(%)', '4.28'), ('3. 계약상대', '시행사'))
        self.http.fetch.side_effect = [(self.viewer, '', None), (data.encode(), '', 'utf-8')]
        a, stats = filing(), {}
        fields = details([a], self.http, stats)
        self.assertEqual(fields[a.id], ['계약명 오피스 신축공사', '계약금액 255,300,000,000원 · 매출액 대비 4.28%', '계약상대 시행사'])
        self.assertEqual(stats['detail_success'], 1)
        a.text = '\n'.join(fields[a.id])
        a.evidence_scope = 'body'
        r, cfg = report(), settings('power')[0]
        append_filings(r, cfg, [a], [], {})
        message = '\n'.join(render(r, cfg))
        self.assertIn('📄 기업 공시 · 원문 항목 확인', message)
        self.assertIn('오피스 신축공사', message)
        self.assertNotIn('변압기', message)

    def test_investment_ambiguous_amounts_and_titled_notices(self):
        data = table(('1. 투자대상', '공장'), ('투자금액(원)', '504,000,000,000'), ('투자목적', '생산 확대'))
        self.assertEqual(_summary(data, '신규시설투자등'), ['투자대상 공장', '투자금액 504,000,000,000원', '투자목적 생산 확대'])
        self.assertEqual(_summary(data + table(('투자금액(원)', '1')), '신규시설투자등'), [])
        self.assertEqual(_summary(table(('1. 제목', '유형자산 처분')), '투자판단관련주요경영사항'), ['공시 내용 유형자산 처분'])

    def test_no_guessing_on_amendment_other_receipt_or_failed_download(self):
        self.http.fetch.side_effect = [(self.viewer, '', 'utf-8'), OSError()]
        stats = {}
        items = [filing(1, '[기재정정]단일판매ㆍ공급계약체결'), filing(2), filing(3)]
        self.assertEqual(details(items, self.http, stats), {})
        self.assertEqual(stats['detail_unavailable'], 2)
        self.assertEqual(self.http.fetch.call_count, 2)
        r = report()
        append_filings(r, settings('power')[0], items, [], {})
        self.assertTrue(all(i['label'] == '공시 목록 확인' and not i['summary'] for i in r['issues']))
