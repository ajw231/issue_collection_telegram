"""Public EDGAR filing metadata for the watchlist. No financial claims from form names."""
import os
import re
import time

from .core import Article, digest, parse_date
from .services import ServiceError


# Keys are exact watchlist names, never matches against free text or product names.
# Identify parent issuers explicitly if the watchlist follows a division.
TICKERS = {
    'Anthropic': 'ANT', 'Microsoft': 'MSFT', 'Alphabet': 'GOOGL', 'Amazon': 'AMZN',
    'Meta Platforms': 'META', 'Oracle': 'ORCL', 'CoreWeave': 'CRWV', 'Nebius': 'NBIS',
    'IREN': 'IREN', 'Alibaba Cloud': 'BABA', 'SK하이닉스': 'SKHY', 'Micron': 'MU',
    'SanDisk': 'SNDK', 'Silicon Motion': 'SIMO', 'NVIDIA': 'NVDA', 'AMD': 'AMD',
    'Broadcom': 'AVGO', 'Marvell Technology': 'MRVL', 'Intel': 'INTC', 'TSMC': 'TSM',
    'Arm Holdings': 'ARM', 'Qualcomm': 'QCOM', 'GlobalFoundries': 'GFS', 'Cerebras': 'CBRS',
    'ASML': 'ASML', 'Applied Materials': 'AMAT', 'Lam Research': 'LRCX', 'ASE Technology': 'ASX',
    'Amkor Technology': 'AMKR', 'Dell Technologies': 'DELL', 'Super Micro Computer': 'SMCI',
    'Hewlett Packard Enterprise': 'HPE', 'Arista Networks': 'ANET', 'Cisco': 'CSCO',
    'Coherent': 'COHR', 'Lumentum': 'LITE', 'Corning': 'GLW', 'Vertiv': 'VRT',
    'Equinix': 'EQIX', 'Digital Realty': 'DLR', '한국전력': 'KEP', 'GE Vernova': 'GEV',
    'Eaton': 'ETN', 'American Electric Power': 'AEP', 'Duke Energy': 'DUK',
    'Dominion Energy': 'D', 'Southern Company': 'SO', 'Exelon': 'EXC',
    'Constellation Energy': 'CEG', 'Vistra': 'VST', 'NextEra Energy': 'NEE',
    'NRG Energy': 'NRG', 'Bloom Energy': 'BE', 'First Solar': 'FSLR', 'Cameco': 'CCJ',
    'Tesla': 'TSLA', 'Fluence Energy': 'FLNC', 'Canadian Solar': 'CSIQ', 'Enphase Energy': 'ENPH',
    'Estée Lauder': 'EL', 'Ulta Beauty': 'ULTA', 'e.l.f. Beauty': 'ELF', 'PepsiCo': 'PEP',
    'Coca-Cola': 'KO', 'Mondelez': 'MDLZ', "McDonald's": 'MCD', 'Starbucks': 'SBUX',
    '쿠팡': 'CPNG', 'Nike': 'NKE', 'Lululemon': 'LULU', 'Walmart': 'WMT', 'Costco': 'COST',
    'Booking Holdings': 'BKNG', 'Trip.com': 'TCOM', 'Airbnb': 'ABNB', 'Expedia': 'EXPE',
    'Marriott': 'MAR', 'Hilton': 'HLT', 'Carnival Corporation': 'CCL', 'Royal Caribbean': 'RCL',
    'Las Vegas Sands': 'LVS', 'Walt Disney': 'DIS', 'Netflix': 'NFLX', 'Spotify': 'SPOT',
    'Live Nation': 'LYV', 'Warner Music Group': 'WMG', 'Sony Music': 'SONY', 'Tencent Music': 'TME',
}
PARENTS = {'Alibaba Cloud': 'Alibaba Group', 'Sony Music': 'Sony Group'}
FORMS = {
    '10-K': '연차보고서', '10-Q': '분기보고서', '20-F': '외국기업 보고서',
    '40-F': '캐나다 기업 보고서', '8-K': '수시보고서', '6-K': '외국기업 수시보고서',
    'S-1': '증권등록신고서', 'F-1': '외국기업 증권등록신고서',
    'S-4': '기업결합 등 증권등록신고서', 'F-4': '외국기업 기업결합 등 증권등록신고서',
    'NT 10-K': '연차보고서 제출 지연 통지', 'NT 10-Q': '분기보고서 제출 지연 통지',
    'NT 20-F': '외국기업 보고서 제출 지연 통지',
}
# Item labels are categories from SEC Form 8-K. They do not specify the transaction terms.
ITEMS = {
    '1.01': '중요 계약 체결', '1.02': '중요 계약 종료', '1.03': '파산·법정관리',
    '1.05': '중대 사이버보안 사고', '2.01': '자산 취득·처분 완료', '2.02': '실적·재무 상태',
    '2.03': '금융채무 등 발생', '2.04': '채무 조기상환·증가 관련 사유 발생',
    '2.05': '사업 철수·처분 관련 비용', '2.06': '중요 손상차손',
    '3.01': '상장 유지·폐지 관련 사항', '3.02': '미등록 지분증권 매각',
    '4.01': '외부감사인 변경', '4.02': '기존 재무제표·감사보고서 등 신뢰 관련 사항',
    '5.01': '경영권 변경', '5.02': '이사·임원 인사 또는 보상', '5.07': '주주 의결 결과',
    '7.01': '공정공시', '8.01': '기타 사항',
}
DIRECTORY = 'https://www.sec.gov/files/company_tickers.json'
CONTACT = 'IndustryBriefing/1.0 (ajw231, https://github.com/ajw231/issue_collection_telegram/issues)'
BLOCKED = ('sec-json', 'access-limited')


def _diagnose(http, diag, err):
    status = re.fullmatch(r'HTTP ([1-5][0-9]{2})', str(err))
    if not status:
        return False
    diag['http_status'] = code = int(status[1])
    if code not in (403, 429):
        return False
    diag['reason'] = 'access_limited'
    if isinstance(getattr(http, 'public_cache', None), dict):
        http.public_cache[BLOCKED] = code
    return True


def _get(http, url):
    # This cache only holds public SEC data within a single run. Never cache or log contact headers.
    cache = getattr(http, 'public_cache', None)
    key = ('sec-json', url)
    if isinstance(cache, dict) and key in cache:
        return cache[key]
    agent = os.getenv('SEC_USER_AGENT', '').strip()
    if not re.fullmatch(r'[ -~]{8,250}', agent):
        agent = CONTACT
    # Sequential requests with a minimum 250 ms gap, below the SEC's 10/s maximum.
    time.sleep(0.25)
    result = http.json(url, ['www.sec.gov' if url == DIRECTORY else 'data.sec.gov'],
                       headers={'User-Agent': agent, 'Accept': 'application/json'}, timeout=8)
    if not isinstance(result, dict):
        raise ValueError('SEC metadata')
    if isinstance(cache, dict):
        cache[key] = result
    return result


def _title(name, form, items):
    base = form.removesuffix('/A')
    label = FORMS[base]
    if base == '8-K' and isinstance(items, str):
        numbers = dict.fromkeys(re.findall(r'\b[0-9]\.\d{2}\b', items))
        labels = [ITEMS[k] for k in numbers if k in ITEMS]
        if labels:
            label = ', '.join(labels)
    correction = '정정 ' if form.endswith('/A') else ''
    return f'{PARENTS.get(name, name)} | {form} {correction}{label}'


def _filings(data, cik, name, sectors, start, end):
    if int(data['cik']) != cik or TICKERS[name] not in data['tickers']:
        raise ValueError('SEC issuer mismatch')
    # Reject symbol reuse for listings where a short ticker alone is ambiguous.
    if name in ('Anthropic', 'SK하이닉스', 'Cerebras'):
        expected = {'Anthropic': 'anthropic', 'SK하이닉스': 'skhynix', 'Cerebras': 'cerebras'}[name]
        if expected not in re.sub('[^a-z]', '', str(data.get('name', '')).lower()):
            raise ValueError('SEC issuer name mismatch')
    recent = data['filings']['recent']
    forms = recent['form']
    columns = ('form', 'acceptanceDateTime', 'accessionNumber')
    if any(not isinstance(recent[k], list) or len(recent[k]) != len(forms) for k in columns):
        raise ValueError('SEC columns')
    items = recent.get('items', [])
    documents = recent.get('primaryDocument', [])
    articles, invalid = [], 0
    for i, form in enumerate(forms):
        if not isinstance(form, str) or form.removesuffix('/A') not in FORMS:
            continue
        value = recent['acceptanceDateTime'][i]
        stamp = parse_date(value) if isinstance(value, str) else None
        if stamp is None:
            invalid += 1
            continue
        if not start <= stamp < end:
            continue
        accession = recent['accessionNumber'][i]
        if not isinstance(accession, str) or not re.fullmatch(r'[0-9]{10}-[0-9]{2}-[0-9]{6}', accession):
            invalid += 1
            continue
        path = f"https://www.sec.gov/Archives/edgar/data/{cik}/{accession.replace('-', '')}/"
        doc = documents[i] if isinstance(documents, list) and i < len(documents) else None
        if not isinstance(doc, str) or not re.fullmatch(r'[a-zA-Z0-9_][a-zA-Z0-9_.-]*\.html?', doc, re.I):
            doc = accession + '-index.html'
        codes = items[i] if isinstance(items, list) and i < len(items) else ''
        articles.append(Article(digest('sec:' + accession), 'sec', 'SEC EDGAR', '해외', 'official',
                                _title(name, form, codes), path + doc, stamp.isoformat(), '', 'headline',
                                list(sectors), 'sec', {s: ['filing'] for s in sectors}))
    return articles, invalid


def _collect_edgar(cfg, start, end, http, checked):
    """Match exact leaders to the SEC directory, then use timezone-aware acceptance times."""
    targets = {}
    for sector, details in cfg['sectors'].items():
        for leader in details.get('leaders', []):
            if leader and leader[0] in TICKERS:
                targets.setdefault(leader[0], {})[sector] = None
    diag = dict(id='sec', name='SEC EDGAR', status='ok', matched=0, companies=len(targets),
                checked=0, missing=[], invalid=0, errors=0)
    if not targets:
        return [], diag
    cache = getattr(http, 'public_cache', None)
    if isinstance(cache, dict) and BLOCKED in cache:
        diag.update(status='failed', reason='access_limited', http_status=cache[BLOCKED])
        return [], diag
    try:
        directory = _get(http, DIRECTORY)
        lookup = {r['ticker']: r['cik_str'] for r in directory.values() if isinstance(r, dict)
                  and isinstance(r.get('ticker'), str) and type(r.get('cik_str')) is int
                  and 0 < r['cik_str'] < 10**10}
    except (ServiceError, OSError, ValueError, RecursionError) as err:
        diag.update(status='failed', reason='directory_unavailable', errors=1)
        _diagnose(http, diag, err)
        return [], diag
    collected = {}
    consecutive = 0
    for name, sectors in targets.items():
        ticker = TICKERS[name]
        cik = lookup.get(ticker)
        if not cik:
            diag['missing'].append(ticker)
            continue
        try:
            data = _get(http, f'https://data.sec.gov/submissions/CIK{cik:010d}.json')
            articles, invalid = _filings(data, cik, name, sectors, start, end)
            collected.update({a.id: a for a in articles})
            diag['invalid'] += invalid
            diag['checked'] += 1
            checked.add(name)
            consecutive = 0
        except (ServiceError, OSError, ValueError, TypeError, KeyError, RecursionError, OverflowError) as err:
            diag['errors'] += 1
            consecutive += 1
            if _diagnose(http, diag, err):
                break
            if consecutive >= 3:
                diag['reason'] = 'service_unavailable'
                break
    diag['matched'] = len(collected)
    if diag['invalid'] or diag['checked'] < diag['companies']:
        diag['status'] = 'partial' if diag['checked'] else 'failed'
    return list(collected.values()), diag


def collect_us(cfg, start, end, http):
    """Retain SEC coverage warnings when company IR can only cover some issuers."""
    from .ir_filings import collect_ir
    checked = set()
    rows, diag = _collect_edgar(cfg, start, end, http, checked)
    if diag['status'] != 'ok':
        extra, diag['ir'] = collect_ir(cfg, start, end, http, checked)
        if diag['ir']['checked']:
            rows.extend(extra)
            diag.update(status='partial', matched=len(rows))
    return rows, diag
