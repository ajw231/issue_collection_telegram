"""Extract only named fields from a matching, unamended DART HTML filing."""
import re
import time
from urllib.parse import parse_qs, urlencode, urlparse

from .core import clean
from .kr_filings import HOST, _CELL, _ROW

_VIEW = re.compile(
    r'viewDoc\(\s*"(\d{14})"\s*,\s*"(\d{1,16})"\s*,\s*"(\d+)"\s*,'
    r'\s*"(\d+)"\s*,\s*"(\d+)"\s*,\s*"(HTML)"\s*(?:,\s*"\d*"\s*)?\)')
_KEYS = ('rcpNo', 'dcmNo', 'eleId', 'offset', 'length', 'dtd')
_FIELDS = {
    '체결계약명': '계약명', '단일판매ㆍ공급계약내용': '계약명', '판매ㆍ공급계약내용': '계약명',
    '계약금액(원)': '계약금액', '계약금액총액(원)': '계약금액', '매출액대비(%)': '매출액 대비',
    '최근매출액대비(%)': '매출액 대비', '계약상대': '계약상대', '계약상대방': '계약상대',
    '투자대상': '투자대상', '투자목적': '투자목적', '투자금액(원)': '투자금액',
    '자기자본대비(%)': '자기자본 대비', '제목': '공시 내용',
}


def _summary(html, subject):
    fields = {}
    for row in _ROW.findall(html):
        cells = [clean(cell) for cell in _CELL.findall(row)]
        if len(cells) < 2:
            continue
        key = re.sub(r'^(?:\d+\.|-)', '', re.sub(r'\s+', '', cells[-2])).replace('·', 'ㆍ')
        label, value = _FIELDS.get(key), cells[-1]
        if not label or not value or value in ('-', '해당없음', '해당 없음') or len(value) > 145:
            continue
        if label in ('계약금액', '투자금액'):
            if not re.fullmatch(r'(?:\d{1,3}(?:,\d{3})+|\d+)', value):
                continue
            value += '원'
        if label in ('매출액 대비', '자기자본 대비'):
            if not re.fullmatch(r'\d+(?:\.\d+)?', value):
                continue
            value += '%'
        fields.setdefault(label, set()).add(value)
    # Never guess which of several tables/amounts applies.
    if any(len(values) > 1 for values in fields.values()):
        return []
    if '공급계약' in subject:
        groups = [('계약명',), ('계약금액', '매출액 대비'), ('계약상대',)]
    elif '시설투자' in subject:
        groups = [('투자대상',), ('투자금액', '자기자본 대비'), ('투자목적',)]
    else:
        groups = [('공시 내용',)]
    return [' · '.join(k + ' ' + next(iter(fields[k])) for k in group if k in fields)
            for group in groups if any(k in fields for k in group)]


def _document_link(article, html):
    link = urlparse(article.url)
    if link.scheme != 'https' or link.netloc != HOST or link.path != '/dsaf001/main.do':
        return None
    receipt = parse_qs(link.query).get('rcpNo')
    docs = {m for m in _VIEW.findall(html) if [m[0]] == receipt}
    if len(docs) != 1:
        return None
    return f'https://{HOST}/report/viewer.do?' + urlencode(dict(zip(_KEYS, docs.pop())))


def details(rows, http, stats):
    """A missing document never removes the original announcement."""
    selected = {}
    stats.update(detail_attempts=0, detail_success=0, detail_unavailable=0)
    for a in rows:
        subject = re.sub(r'\s+', '', a.title.split('|', 1)[-1])
        if (a.source_id != 'dart' or not re.search('공급계약체결|신규시설투자|투자판단관련주요경영사항', subject)
                or re.search('정정|해지|취소|철회|변경|첨부', subject)):
            continue
        stats['detail_attempts'] += 1
        try:
            time.sleep(.7)
            raw, _, enc = http.fetch(a.url, [HOST], timeout=10)
            link = _document_link(a, raw.decode(enc or 'utf-8'))
            if link:
                time.sleep(.7)
                raw, _, enc = http.fetch(link, [HOST], timeout=10)
                lines = _summary(raw.decode(enc or 'utf-8'), subject)
                if lines:
                    selected[a.id] = lines
        except (RuntimeError, OSError, LookupError, ValueError):
            continue
    stats['detail_success'] = len(selected)
    stats['detail_unavailable'] = stats['detail_attempts'] - len(selected)
    return selected
