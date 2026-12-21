"""Preserve official or publisher titles when article-level summary verification fails."""
import re
import unicodedata
from urllib.parse import urlparse

from .core import clean, domain_allowed, parse_date, review_company
from .priority import SUBJECT, news_priority, out_of_scope


def screen(pool, cfg):
    """Evaluate every candidate before the bounded semantic sampling step."""
    scores = {s: {} for s in cfg['sectors']}
    for article in pool:
        for sector in article.sectors:
            if sector in scores:
                score = news_priority(article, sector, cfg)
                if score:
                    scores[sector][article.id] = score
    return scores


def _normalized(title):
    title = unicodedata.normalize('NFKC', clean(title)).casefold()
    return re.sub(r'[\s"“”‘’,·]+', '', title)


def _publisher_title(article):
    title = clean(article.title)
    return re.sub(r'\s+-\s+' + re.escape(article.source_name) + '$', '', title, flags=re.I)


def _trusted(article, sources, start, end):
    source = sources.get(article.source_id)
    date = parse_date(article.published_at)
    if (not source or not date or not start <= date < end or article.kind != source['kind']
            or article.kind not in ('media', 'official') or not clean(article.title)):
        return False
    try:
        parts = urlparse(article.url)
        return (parts.scheme in ('https', 'http') and not parts.username and not parts.password
                and (domain_allowed(article.url, source['domains']) or
                     (parts.hostname == 'news.google.com' and parts.path.startswith(('/rss/articles/', '/articles/', '/read/')))))
    except ValueError:
        return False


def finish_news(report, pool, cfg, sources, scores, start, end):
    """Never substitute an unverified model title, number, summary or link for a source headline."""
    by_id = {a.id: a for a in pool}
    outlets = {s['id']: s for s in sources}
    decisions = []
    report['headline_review'] = {'pool': len(by_id), 'decisions': decisions}
    validated, used, titles = [], set(), set()
    for item in report['issues']:
        sector = item['sector']
        originals = [by_id[i] for i in item['article_ids'] if i in by_id]
        if originals and all(out_of_scope(a, sector, cfg) for a in originals):
            decisions.append(dict(ids=item['article_ids'], sector=sector, outcome='off_topic'))
            continue
        validated.append(item)
        item['importance'] = max([item['importance']] + [scores[sector].get(a.id, 0) for a in originals])
        used.update(item['article_ids'])
        titles.update(_normalized(_publisher_title(a)) for a in originals)
    report['issues'] = validated
    # Do not re-add a draft deliberately rejected as unrelated, routine or redundant.
    excluded = {(d['sector'], d.get('repair_ref')) for d in report.get('filtered_issues', ())
                if d.get('reason') in ('out_of_scope', 'duplicate', 'not_material')}
    blocked = {(d['sector'], aid) for d in report.get('filtered_issues', ())
               if d.get('decision') in ('out_of_scope', 'not_material', 'duplicate')
               for aid in d.get('known_article_ids', ())}
    for draft in report.get('rejected_candidates', ()):
        sector = draft['sector']
        if (sector, draft['ref']) in excluded:
            blocked.update((sector, i) for i in draft['known_article_ids'])
            continue
        if (draft.get('importance') not in (3, 4, 5)
                or not set(draft.get('problems', ())) & {'원문에 없는 근거', '사업 관련성 근거 확인 실패'}):
            continue
        # An otherwise material draft with a bad quote may recover the actual
        # source headline if the subject can be matched without the generated text.
        for aid in draft['known_article_ids']:
            a = by_id.get(aid)
            if not a or out_of_scope(a, sector, cfg):
                continue
            leaders = cfg['sectors'][sector].get('leaders', ())
            if SUBJECT[sector].search(a.title) or review_company(a, leaders):
                scores[sector].setdefault(aid, 3)
    options = {}
    for sector, ranked in scores.items():
        for aid, score in ranked.items():
            if (sector, aid) in blocked:
                decisions.append(dict(id=aid, sector=sector, outcome='excluded_by_audit'))
                continue
            a = by_id.get(aid)
            if a is None:
                decisions.append(dict(id=aid, sector=sector, outcome='missing_candidate'))
                continue
            # Prefer a concrete business subject over a diversified parent name.
            match = bool(SUBJECT[sector].search(a.title))
            rank = (score, match, 'company' in a.discovery.get(sector, []))
            if aid not in options or rank > options[aid][0]:
                options[aid] = rank, sector
    for aid, (rank, sector) in options.items():
        a = by_id[aid]
        title = _publisher_title(a)
        decision = dict(id=aid, sector=sector, score=rank[0])
        decisions.append(decision)
        if aid in used or _normalized(title) in titles:
            decision['outcome'] = 'covered'
            continue
        if not _trusted(a, outlets, start, end):
            decision['outcome'] = 'invalid_source'
            continue
        decision['outcome'] = 'headline_only'
        titles.add(_normalized(title))
        # The publisher's original wording is the only permitted content on this path.
        source = dict(id=a.source_id, name=a.source_name, region=a.region, url=a.url,
                      published_at=a.published_at, scope='headline')
        report['issues'].append(dict(sector=sector, event_type='headline', importance=rank[0],
                                     title=title if len(title) <= 300 else title[:299] + '…',
                                     summary=[], label='원제만 확인', article_ids=[a.id], sources=[source]))
    report['headline_review']['included'] = sum(d['outcome'] == 'headline_only' for d in decisions)
    report['headline_review']['priority_candidates'] = len(options)
