"""Telegram editions for the AI, energy and consumer channels."""
from datetime import datetime
from html import escape
import re
import unicodedata

from .core import KST, canonical_url


ICONS = {'ai': '🧠', 'power': '⚡', 'consumer': '🛍️'}
SECTIONS = {'industry': '산업·정책', 'company': '기업 동향', 'demand': '수요·신규 트렌드'}
PRIORITIES = {5: '🔴 핵심 이슈', 4: '🟠 주요 이슈', 3: '🟡 기업·산업 동향'}
POLICY_STAGES = {
    'proposal': '법안 발의·제안', 'committee': '위원회 단계', 'one_chamber': '한쪽 의회 통과',
    'both_chambers': '양원 통과', 'enacted': '법률 성립', 'effective': '시행',
    'regulatory_proposal': '규칙안·의견 수렴', 'regulatory_final': '규제기관 최종 결정',
    'court': '법원 판단', 'unclear': '진행 단계 미확인',
}
MESSAGE_LIMIT = 3900


def _normalized(text):
    # Keep signs, decimals, units and digits. A revised figure is a separate update.
    return re.sub(r'''[\s'"“”‘’·,]+''', '', unicodedata.normalize('NFKC', text).casefold())


def _proof(issue):
    checked = issue['label'] in ('공식 원문 대조·자동', '복수 출처 대조·자동')
    return checked, issue['label'] != '제목만 확인', len(issue['sources']), issue.get('importance', 0)


def deduplicate(issues):
    """Prefer the stronger verified version without inventing a cross-check label."""
    unique = {}
    for issue in issues:
        facts = '' if issue['label'] == '제목만 확인' else _normalized(' '.join(issue['summary']))
        key = (_normalized(issue['title']), issue.get('policy_stage'), facts)
        if issue.get('event_type') == 'filing':
            key = ('filing', issue['article_ids'][0])
        if key not in unique or _proof(issue) > _proof(unique[key]):
            unique[key] = issue
    return list(unique.values())


def _size(text):
    # Count the full escaped markup conservatively, including surrogate pairs.
    return len(text.encode('utf-16-le')) // 2


def _header(report, config):
    topic = report['topic']
    name = config['groups'][topic]['name']
    if report.get('supplemental'):
        name += ' 보충'
    start = datetime.fromisoformat(report['start']).astimezone(KST)
    end = datetime.fromisoformat(report['end']).astimezone(KST)
    period = '오전' if end.hour < 12 else '오후'
    return (f"<b>{ICONS[topic]} {escape(name)} / {end:%y.%m.%d} {period}</b>\n"
            f"🕒 {start:%m/%d %H:%M} → {end:%m/%d %H:%M} KST")


def _source_link(source):
    name = escape(source['name'])
    try:
        canonical_url(source['url'])
    except ValueError:
        return name
    link = f'<a href="{escape(source["url"], quote=True)}">{name}</a>'
    return link if _size(link) <= 3000 else name + ' (긴 링크 생략)'


def _issue_lines(issue, index, config):
    sector = config['sectors'][issue['sector']]['name']
    lines = [f"<b>{index}. {escape(issue['title'], quote=False)}</b>"]
    tags = [sector, issue['label']]
    if config.get('scenario_mode'):
        if issue.get('event_type') == 'filing':
            tags = ['📄 기업 공시', issue['label']]
        elif issue.get('event_type') != 'headline':
            tags.insert(0, SECTIONS.get(issue.get('event_type'), '산업·정책'))
        if issue.get('filing_at'):
            label = '게시' if any(s.get('id') == 'dart' for s in issue['sources']) else '접수'
            tags.append(datetime.fromisoformat(issue['filing_at']).astimezone(KST).strftime('%m/%d %H:%M ') + label)
    if issue.get('event_type') == 'policy':
        tags.append(POLICY_STAGES.get(issue.get('policy_stage'), '진행 단계 미확인'))
    lines.append(' · '.join(escape(t) for t in tags))
    lines.extend('• ' + escape(line, quote=False) for line in issue['summary'])
    links = [_source_link(source) for source in issue['sources']]
    if links:
        joined = ' · '.join(links)
        if _size(joined) <= 3000:
            lines.append('↗ ' + joined)
        else:
            lines.extend('↗ ' + link for link in links)
    return lines


def render(report, config):
    """Pack complete articles where possible, splitting oversized ones at HTML-safe lines."""
    header = _header(report, config)
    current = header
    errors = report.get('sector_errors', {})
    if errors:
        names = [config['sectors'][s]['name'] for s in errors]
        current += '\n⚠️ 검토 미완료 부문 · ' + escape(', '.join(names))
    unavailable = [s['name'] for s in report.get('coverage', [])
                   if s.get('status') == 'failed' and not s.get('supplemental')]
    if unavailable:
        current += '\n⚠️ 수집 실패 매체 · ' + escape(', '.join(unavailable))
    incomplete = [s for s in report.get('filings', {}).get('sources', []) if s['status'] != 'ok']
    for source in incomplete:
        notice = '일부 조회' if source['status'] == 'partial' else '조회 실패'
        if source.get('ir', {}).get('checked'):
            notice += f" · 기업 IR {source['ir']['checked']}곳 확인"
        current += '\nℹ️ ' + escape(source['name'] + ' 공시 ' + notice)
    if not report['issues']:
        if not errors and not unavailable and not incomplete:
            current += '\n\n이번 집계에서 새로 확인된 주요 이슈가 없습니다.'
        elif not errors:
            current += '\n\n조회한 범위에서 선정된 이슈가 없습니다.'
        return [current]

    names = PRIORITIES if config.get('scenario_mode') else SECTIONS
    sections = {key: [] for key in names}
    for issue in report['issues']:
        event = issue.get('event_type')
        key = event if event in SECTIONS else 'industry'
        if config.get('scenario_mode'):
            key = max(3, min(5, issue.get('importance', 3)))
        sections[key].append(issue)

    messages = []
    number = 0
    for section, issues in sections.items():
        heading = f"\n\n<b>{names[section]}</b>"
        for position, issue in enumerate(sorted(issues, key=lambda i: -i.get('importance', 0))):
            number += 1
            lines = _issue_lines(issue, number, config)
            prefix = heading + '\n' if position == 0 else '\n\n'
            if _size(current + prefix + '\n'.join(lines)) > MESSAGE_LIMIT and current != header:
                messages.append(current)
                current = header
                prefix = heading + '\n'
            for line in lines:
                if _size(current + prefix + line) > MESSAGE_LIMIT:
                    messages.append(current)
                    current = header + heading + f' · {number}번 계속'
                    prefix = '\n'
                current += prefix + line
                prefix = '\n'
    messages.append(current)
    return messages
