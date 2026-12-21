"""Issuer-published SEC filing feeds. Their dates are not SEC acceptance timestamps."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, time, timedelta
from email.utils import parsedate_to_datetime
import re
from urllib.parse import urlparse
import xml.etree.ElementTree as ET
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .core import Article, KST, canonical_url, clean, digest
from .us_filings import FORMS, TICKERS, _title


# These links are published on the respective issuer's IR site under RSS or SEC filings.
FEEDS = {
    'NVIDIA': 'https://investor.nvidia.com/rss/SECFiling.aspx?Exchange=CIK&Symbol=0001045810',
    'Meta Platforms': 'https://investor.atmeta.com/rss/SECFiling.aspx?Exchange=CIK&Symbol=0001326801',
    'Arista Networks': 'https://investors.arista.com/rss/SECFiling.aspx?Exchange=CIK&Symbol=0001596532',
    'AMD': 'https://ir.amd.com/financial-information/sec-filings/rss',
    'Marvell Technology': 'https://investor.marvell.com/sec-filings/all-sec-filings/rss',
    'Broadcom': 'https://investors.broadcom.com/rss/sec-filings.xml',
    'Applied Materials': 'https://ir.appliedmaterials.com/rss/sec-filings.xml',
    'Silicon Motion': 'https://ir.siliconmotion.com/rss-sec-filings',
    'Equinix': 'https://investor.equinix.com/sec-filings/all-sec-filings/rss',
    'Enphase Energy': 'https://investor.enphase.com/rss/sec-filings.xml',
    'Constellation Energy': 'https://investors.constellationenergy.com/rss/sec-filings.xml',
    'Canadian Solar': 'https://investors.canadiansolar.com/rss/sec-filings.xml',
    'Exelon': 'https://investors.exeloncorp.com/rss/sec-filings.xml',
    'Vistra': 'https://investor.vistracorp.com/sec-filings/all-sec-filings/rss',
    'Bloom Energy': 'https://investor.bloomenergy.com/rss/SECFiling.aspx?Exchange=CIK&Symbol=0001664703',
    'Nike': 'https://investors.nike.com/sec-filings/all-sec-filings/rss',
    'Coca-Cola': 'https://investors.coca-colacompany.com/filings-reports/all-sec-filings/rss',
    'Walmart': 'https://stock.walmart.com/sec-filings/all-sec-filings/rss',
    'Hilton': 'https://ir.hilton.com/sec-filings/all-sec-filings/rss',
}
_FORM = re.compile(r'(?:^|\s+-\s+)(?:Form\s+)?((?:' + '|'.join(map(re.escape, FORMS)) + r')(?:/A)?)(?=\s|:|$)', re.I)


def _cutoff(text):
    # Feeds use 00:00 placeholders. Process the bulletin once its local day has closed.
    try:
        stamp = parsedate_to_datetime(text)
    except ValueError:
        for fmt in ('%B %d, %Y', '%b %d, %Y', '%m/%d/%y', '%m/%d/%Y'):
            try:
                stamp = datetime.strptime(text.strip(), fmt)
                break
            except ValueError:
                continue
        else:
            raise
    if stamp.tzinfo and stamp.time() != time.min:
        return stamp.date(), stamp.astimezone(KST)
    if not stamp.tzinfo and stamp.time() != time.min:
        raise ValueError('Missing bulletin timezone')
    zone = stamp.tzinfo
    if zone is None or stamp.utcoffset() in (timedelta(hours=-4), timedelta(hours=-5)):
        try:
            zone = ZoneInfo('America/New_York')
        except ZoneInfoNotFoundError:
            if not zone:
                from datetime import timezone
                zone = timezone(timedelta(hours=-5))
    end = datetime.combine(stamp.date() + timedelta(days=1), time.min, zone)
    return stamp.date(), end.astimezone(KST)


def _parse(raw, name, sectors, start, end):
    if b'<!DOCTYPE' in raw.upper() or b'<!ENTITY' in raw.upper():
        raise ValueError('Unsafe feed')
    root = ET.fromstring(raw)
    channel = root.find('channel')
    if channel is None or not channel.findall('item'):
        raise ValueError('Unrecognized or empty feed')
    host = urlparse(FEEDS[name]).hostname
    prefix = 'https://' + host
    origin = 'ir-' + TICKERS[name].lower()
    found = {}
    invalid = 0
    for item in channel.findall('item'):
        match = _FORM.search(clean(item.findtext('title')))
        if not match:
            continue
        form = match[1].upper()
        try:
            day, cutoff = _cutoff(item.findtext('pubDate', ''))
            if not start <= cutoff < end:
                continue
            link = item.findtext('link', '').strip()
            # Some IR syndicators duplicate the same HTTPS origin in their links.
            if link.startswith(prefix + prefix + '/'):
                link = link[len(prefix):]
            parts = urlparse(link)
            if parts.scheme != 'https' or parts.netloc != host or not parts.path.strip('/'):
                raise ValueError('Outside issuer domain')
            link = canonical_url(link)
        except (TypeError, ValueError, OverflowError):
            invalid += 1
            continue
        accession = re.search(r'/([0-9]{10}-[0-9]{2}-[0-9]{6})(?:/|\.|$)', parts.path)
        key = digest('sec:' + accession[1]) if accession else digest(link)
        found[key] = Article(key, 'sec', f'기업 IR · {day:%m/%d} 게시일', '해외', 'official',
                             _title(name, form, ''), link, cutoff.isoformat(), '', 'headline',
                             list(sectors), origin, {s: ['filing'] for s in sectors})
    return list(found.values()), invalid


def collect_ir(cfg, start, end, http, checked=()):
    targets = {}
    for sector, details in cfg['sectors'].items():
        for entry in details.get('leaders', []):
            if entry and entry[0] in FEEDS and entry[0] not in checked:
                targets.setdefault(entry[0], {})[sector] = None
    stats = dict(companies=len(targets), checked=0, matched=0, invalid=0,
                 failed=[], time_basis='issuer_publication_or_day_end')

    def read(name):
        url = FEEDS[name]
        host = urlparse(url).hostname
        try:
            raw, final, _ = http.fetch(url, [host], timeout=6)
            if urlparse(final).hostname != host:
                raise ValueError('Unexpected issuer host')
            return _parse(raw, name, targets[name], start, end)
        except (ET.ParseError, RuntimeError, OSError, ValueError, LookupError, TypeError):
            return None, 0

    rows = []
    with ThreadPoolExecutor(max_workers=3) as pool:
        for name, (items, invalid) in zip(targets, pool.map(read, targets)):
            if items is None:
                stats['failed'].append(TICKERS[name])
                continue
            stats['checked'] += 1
            stats['invalid'] += invalid
            rows.extend(items)
    stats['matched'] = len(rows)
    return rows, stats
