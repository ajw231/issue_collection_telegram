import copy
from html.parser import HTMLParser
import unittest

from briefing.edition import deduplicate, render


CONFIG = {
    'groups': {'ai': {'name': 'AI 인프라'}, 'power': {'name': '전력·에너지'},
               'consumer': {'name': '소비·엔터'}},
    'sectors': {'ai_cloud': {'name': '클라우드'}, 'power': {'name': '전력기기'},
                'beauty': {'name': '화장품'}},
}


def item(number, **changes):
    issue = {'title': f'계약 {number}건 체결', 'sector': 'ai_cloud', 'event_type': 'company',
             'importance': 3, 'label': '단일 출처', 'article_ids': ['same-source'],
             'summary': ['고객사와 계약을 체결했다.'],
             'sources': [{'name': 'A&B', 'url': 'https://example.com/x?a=1&b=2'}]}
    return {**issue, **changes}


def report(issues):
    return {'topic': 'ai', 'issues': issues, 'start': '2026-12-13T20:00:00+09:00',
            'end': '2026-12-14T08:00:00+09:00'}


class BalancedHTML(HTMLParser):
    def __init__(self):
        super().__init__()
        self.stack = []

    def handle_starttag(self, tag, attrs):
        if tag not in ('b', 'a'):
            raise ValueError(tag)
        self.stack.append(tag)

    def handle_endtag(self, tag):
        if self.stack.pop() != tag:
            raise ValueError(tag)


class EditionTests(unittest.TestCase):
    def test_sections_links_and_policy_stage(self):
        data = report([item(1, title='A&B <공급> 계약'),
                       item(2, event_type='policy', policy_stage='one_chamber'),
                       item(3, event_type='demand')])
        text, = render(data, CONFIG)
        for phrase in ('🧠 AI 인프라 / 26.12.14 오전', '12/13 20:00 → 12/14 08:00 KST',
                       '기업 동향', '산업·정책', '수요·신규 트렌드', '한쪽 의회 통과',
                       '단일 출처', 'A&amp;B &lt;공급&gt; 계약', 'href="https://example.com/x?a=1&amp;b=2"'):
            self.assertIn(phrase, text)
        self.assertNotIn('목표', text)

    def test_empty_daily_and_partial_errors_are_distinct(self):
        data = report([])
        data.update(topic='consumer', start='2026-12-13T19:00:00+09:00', end='2026-12-14T19:00:00+09:00')
        text, = render(data, CONFIG)
        self.assertIn('12/13 19:00 → 12/14 19:00 KST', text)
        self.assertIn('새로 확인된 주요 이슈가 없습니다', text)
        data.update(sector_errors={'beauty': 'internal diagnostic'}, topic='power')
        text, = render(data, CONFIG)
        self.assertIn('⚡ 전력·에너지', text)
        self.assertIn('검토 미완료 부문 · 화장품', text)
        self.assertNotIn('internal diagnostic', text)
        self.assertNotIn('없습니다', text)

    def test_shared_source_can_have_multiple_events_and_updated_numbers(self):
        original = item(1)
        repeated = copy.deepcopy(original)
        repeated.update(title='계약  1건 체결', label='복수 출처 대조·자동', article_ids=['other-source'])
        changed = item(1, summary=['계약 금액을 5억 원으로 수정했다.'])
        separate = item(2)
        self.assertEqual(deduplicate([original, repeated, changed, separate]), [repeated, changed, separate])

    def test_many_events_and_oversized_blocks_preserve_renderable_html(self):
        issues = [item(n) for n in range(100)]
        issues[0]['summary'] = ['&' * 450, '🧠' * 450, '<' * 450]
        issues[1]['sources'] = [{'name': '언론사', 'url': 'https://example.com/' + 'a' * 1800} for _ in range(6)]
        messages = render(report(issues), CONFIG)
        self.assertGreater(len(messages), 1)
        for message in messages:
            self.assertLessEqual(len(message.encode('utf-16-le')) // 2, 4096)
            parser = BalancedHTML()
            parser.feed(message)
            parser.close()
            self.assertEqual(parser.stack, [])
        for issue in issues:
            self.assertEqual(''.join(messages).count(issue['title']), 1)
