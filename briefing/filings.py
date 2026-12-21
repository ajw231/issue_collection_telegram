"""Independent official filing review. A notice proves its existence, not undisclosed terms."""
import re
from urllib.parse import urlparse

from .core import clean, parse_date
from .dart_details import details
from .kr_filings import collect_kr
from .us_filings import collect_us


# Review the whole list of matched notices, including corrections and withdrawals.
# Routine administration is excluded unless the title also signals a material decision.
_MATERIAL = re.compile(
    r'정정|취소|철회|해지|해제|계약|공급|수주|투자|증설|생산|영업정지|거래정지|회생|파산|상장폐지|'
    r'분기보고서|반기보고서|사업보고서|실적|손익|매출|전망|공정공시|잠정|주요사항|'
    r'증자|감자|배당|분할|합병|양수|양도|소각|자기주식|최대주주|경영권|전환사채|소송|'
    r'8-K.*(?:실적|계약|재무|파산|인수|처분)|10-[KQ]|20-F|40-F|/A\b', re.I)
_ROUTINE = re.compile(
    r'^(?:임원ㆍ?주요주주특정증권등소유상황보고서|임원등특정증권등소유상황보고서|'
    r'주주명부폐쇄|주주총회소집|의결권대리행사권유|기업설명회.*개최|'
    r'사외이사의선임|감사인선임|준법지원인|임시주주총회결과|주식등의대량보유상황보고서\(약식\)|'
    r'주식매수선택권부여에관한신고|정기주주총회결과|증권발행실적보고서)')


def filing_priority(article):
    subject = re.sub(r'\s+', '', article.title.split('|', 1)[-1])
    if _MATERIAL.search(subject):
        return 5
    if article.source_id == 'dart' and _ROUTINE.search(subject):
        return 0
    return 4


def collect_filings(cfg, start, end, http):
    items, diagnostics = {}, []
    for name, source, collector in [('DART', 'dart', collect_kr), ('SEC EDGAR', 'sec', collect_us)]:
        try:
            rows, stats = collector(cfg, start, end, http)
        except Exception as exc:
            # Do not expose network exception strings, and never cancel the other feed.
            rows = []
            stats = dict(id=source, name=name, status='failed', matched=0, reason=type(exc).__name__)
        diagnostics.append(stats)
        for a in rows:
            stamp = parse_date(a.published_at)
            if (not stamp or not start <= stamp < end or not a.title.strip() or not a.id
                    or a.kind != 'official' or not set(a.sectors).intersection(cfg['sectors'])
                    or urlparse(a.url).scheme != 'https'):
                stats['status'] = 'partial'
                stats['invalid'] = stats.get('invalid', 0) + 1
                continue
            items.setdefault(a.id, a)
        if source == 'dart':
            # Only fetch details for admitted and timestamp-checked notices.
            extracted = details(list(items.values()), http, stats)
            for key, lines in extracted.items():
                items[key].text = '\n'.join(lines)
                items[key].evidence_scope = 'body'
        print(f"{cfg['topic']} · {name} 공시 · {stats['status']} · 관심기업 {stats['matched']}건"
              f" · 조회 {stats.get('examined', stats.get('checked', 0))} · {stats.get('reason', '')}", flush=True)
    return list(items.values()), diagnostics


def append_filings(report, cfg, filings, diagnostics, sent):
    log = {'sources': diagnostics, 'matched': len(filings), 'decisions': [], 'included': 0}
    report['filings'] = log
    # Keep similar notices with separate receipt numbers (including same-day amendments).
    by_url = {src['url']: item for item in report['issues'] for src in item['sources']}
    for a in sorted(filings, key=lambda row: row.published_at, reverse=True):
        score = filing_priority(a)
        sectors = [s for s in a.sectors if s in cfg['sectors']]
        record = {'id': a.id, 'sectors': sectors, 'title': a.title, 'url': a.url, 'time': a.published_at}
        log['decisions'].append(record)
        if a.id in sent:
            record['decision'] = 'already_sent'
            continue
        if not score:
            record['decision'] = 'routine_notice'
            continue
        if a.url in by_url:
            item = by_url[a.url]
            if a.id not in item['article_ids']:
                item['article_ids'].append(a.id)
            if not a.origin.startswith('ir-'):
                item['filing_at'] = a.published_at
            item['importance'] = max(score, item['importance'])
            record['decision'] = 'linked'
        else:
            lines = a.text.splitlines() if a.source_id == 'dart' and a.evidence_scope == 'body' else []
            item = dict(sector=sectors[0], related_sectors=sectors, title=clean(a.title), summary=lines,
                        importance=score, event_type='filing', label='원문 항목 확인' if lines else '공시 목록 확인',
                        filing_at=None if a.origin.startswith('ir-') else a.published_at,
                        article_ids=[a.id], sources=[dict(id=a.source_id, name=a.source_name, region=a.region,
                        url=a.url, published_at=a.published_at, scope=a.evidence_scope)])
            by_url[a.url] = item
            report['issues'].append(item)
            record['decision'] = 'included'
        log['included'] += 1
