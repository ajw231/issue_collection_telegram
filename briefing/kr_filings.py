"""Public DART daily lists. Use the row's receipt time, never the date prefix of its ID."""
from datetime import datetime, timedelta
import re
import time
import unicodedata
from urllib.parse import urlencode

from .core import Article, KST, clean, digest


HOST = 'dart.fss.or.kr'
PAGE_SIZE = 100
MAX_PAGES = 50  # per calendar day; report a partial scan if a busy day overflows
_EXTRA_NAMES = {
    '네이버': ('NAVER',), 'KT클라우드': ('케이티클라우드',),
    '한국전력': ('한국전력공사',), '한전기술': ('한국전력기술',),
    '대상 식품': ('대상',), '젝시믹스': ('브랜드엑스코퍼레이션',),
    '에스엠엔터테인먼트': ('에스엠',),
    'JYP엔터테인먼트': ('JYP Ent.', '제이와이피엔터테인먼트'),
    'YG엔터테인먼트': ('와이지엔터테인먼트',),
    'CJ ENM': ('씨제이이엔엠',), 'CJ CGV': ('씨제이씨지브이',),
    'CJ올리브영': ('씨제이올리브영',), 'SK온': ('에스케이온',),
}
_ROW = re.compile(r'<tr\b[^>]*>(.*?)</tr\s*>', re.S | re.I)
_CELL = re.compile(r'<td\b[^>]*>(.*?)</td\s*>', re.S | re.I)
_ANCHOR = re.compile(r'<a\b[^>]*>(.*?)</a\s*>', re.S | re.I)
_RECEIPT = re.compile(r'(?:[?&]rcpNo=|openReportViewer\(\s*["\']|id=["\']r_)(\d{14})(?!\d)', re.I)
_DATE = re.compile(r'(\d{4})[.\-/](\d\d)[.\-/](\d\d)')
_TIME = re.compile(r'(\d{1,2}):(\d\d)(?::(\d\d))?')
_EMPTY = re.compile(r'(?:검색|조회|공시|접수|해당|자료|데이터|내역)[^<>]{0,60}없(?:습니|음)|(?:전체|총)\s*0\s*건')


def _company(value):
    value = unicodedata.normalize('NFKC', value).casefold()
    value = re.sub(r'\s+', '', value)
    return re.sub(r'^(?:주식회사|\(주\))|(?:주식회사|\(주\))$', '', value)


def _issuers(cfg):
    index = {}
    for sector, detail in cfg['sectors'].items():
        for leader in detail.get('leaders', []):
            for alias in (*leader, *_EXTRA_NAMES.get(leader[0], ())):
                sectors = index.setdefault(_company(alias), [])
                if sector not in sectors:
                    sectors.append(sector)
    return index


def _page(document, day):
    records, malformed = [], 0
    # The daily list's clock refers to publication. The receipt column can
    # point to the original document for attachments or the next business day.
    dates = [clean(cells[4]) for row in _ROW.findall(document)
             if len(cells := _CELL.findall(row)) >= 5]
    dated_list = any(day.strftime('%Y.%m.%d') in value for value in dates)
    for row in _ROW.findall(document):
        cells = _CELL.findall(row)
        if not cells:
            continue
        if len(cells) < 5:
            if _RECEIPT.search(row):
                malformed += 1
            continue
        clock = _TIME.search(clean(cells[0]))
        date = _DATE.search(clean(cells[4]))
        receipt = _RECEIPT.search(cells[2])
        # Market badges live outside the issuer link. Do not match a filer,
        # a name embedded in a fund title or an affiliate by substring.
        issuer = next((clean(a) for a in _ANCHOR.findall(cells[1]) if clean(a)), clean(cells[1]))
        title = clean(cells[2])
        if not all((clock, date, receipt, issuer, title)):
            malformed += 1
            continue
        try:
            stamp = datetime(*map(int, date.groups()), *map(int, clock.groups('0')), tzinfo=KST)
        except ValueError:
            malformed += 1
            continue
        if stamp.date() != day:
            if not dated_list:
                malformed += 1
                continue
            stamp = datetime.combine(day, stamp.timetz())
        records.append((receipt[1], stamp, issuer, title))
    return records, malformed


def collect_kr(cfg, start, end, http):
    """Collect every matched filing in [start, end). No token or model call."""
    issuers = _issuers(cfg)
    matched, warnings = {}, []
    stats = dict(id='dart', name='DART', pages=0, examined=0, warnings=warnings)
    day = start.astimezone(KST).date()
    last = (end.astimezone(KST) - timedelta(microseconds=1)).date()
    while day <= last:
        seen = set()
        for page in range(1, MAX_PAGES + 1):
            query = urlencode(dict(selectDate=day.strftime('%Y%m%d'), currentPage=page, maxResults=PAGE_SIZE))
            url = f'https://{HOST}/dsac001/search.ax?{query}'
            try:
                if page > 1 and (url, (HOST,)) not in (getattr(http, 'public_cache', None) or {}):
                    time.sleep(0.25)
                raw, _, charset = http.fetch(url, [HOST], timeout=10)
                document = raw.decode(charset or 'utf-8')
            except (RuntimeError, OSError, LookupError, ValueError):
                warnings.append(f'{day}/{page}:fetch_failed')
                break
            records, broken = _page(document, day)
            if not records:
                if not broken and _EMPTY.search(clean(document)):
                    stats['pages'] += 1
                else:
                    warnings.append(f'{day}/{page}:unrecognized_page')
                break
            ids = {r[0] for r in records}
            if not ids - seen:
                warnings.append(f'{day}/{page}:repeated_page')
                break
            if broken:
                warnings.append(f'{day}/{page}:invalid_rows={broken}')
            stats['pages'] += 1
            stats['examined'] += len(ids - seen)
            seen.update(ids)
            for receipt, stamp, issuer, title in records:
                sectors = issuers.get(_company(issuer))
                if not sectors or not start <= stamp < end or receipt in matched:
                    continue
                link = f'https://{HOST}/dsaf001/main.do?rcpNo={receipt}'
                matched[receipt] = Article(
                    digest(link + '|' + title + '|' + stamp.date().isoformat()), 'dart', 'DART', '국내', 'official', f'{issuer} | {title}', link,
                    stamp.isoformat(), '', 'headline', list(sectors), 'dart',
                    discovery={s: ['filing'] for s in sectors})
            # DART's recent-disclosure view is descending by receipt time.
            if min(r[1] for r in records) < start:
                break
            total = re.search(r'(?:전체|총)\s*([\d,]+)\s*건', clean(document))
            if total and len(seen) >= int(total[1].replace(',', '')):
                break
            if not total and len(records) + broken < PAGE_SIZE:
                break
        else:
            warnings.append(f'{day}:page_limit')
        day += timedelta(days=1)
    stats.update(matched=len(matched), status='ok' if not warnings else 'partial' if stats['pages'] else 'failed')
    return list(matched.values()), stats
