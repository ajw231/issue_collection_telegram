from __future__ import annotations

import hashlib
import html
import json
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from itertools import zip_longest
from html.parser import HTMLParser
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse
import xml.etree.ElementTree as ET

KST = timezone(timedelta(hours=9), "Asia/Seoul")


def window_for(now: datetime, mode="rolling_0700", cutoff_hour=7):
    now = now.astimezone(KST)
    if mode == "previous_calendar_day":
        end = now.replace(hour=0, minute=0, second=0, microsecond=0)
    elif mode == "rolling_0700":
        end = now.replace(hour=cutoff_hour, minute=0, second=0, microsecond=0)
        if now < end:
            end -= timedelta(days=1)
    elif mode in ("half_day", "twice_daily"):
        morning = 7 if mode == "half_day" else cutoff_hour
        evening = morning + 12
        end = now.replace(hour=evening if now.hour >= evening else morning, minute=0, second=0, microsecond=0)
        if now < end:
            end -= timedelta(hours=12)
        return end - timedelta(hours=12), end
    else:
        raise ValueError("지원하지 않는 집계 방식")
    return end - timedelta(days=1), end


def parse_date(value):
    if not value:
        return None
    try:
        result = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except (ValueError, TypeError):
        try:
            result = parsedate_to_datetime(value)
        except (ValueError, TypeError, OverflowError):
            return None
    # Unknown timezone is not silently treated as local or UTC.
    return result.astimezone(KST) if result.tzinfo else None


def clean(value):
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", value or ""))).strip()


def canonical_url(url):
    parts = urlparse(url)
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.username:
        raise ValueError("허용하지 않는 기사 URL")
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
             if not k.lower().startswith("utm_") and k.lower() not in ("fbclid", "gclid")]
    return urlunparse((parts.scheme, parts.netloc.lower(), parts.path or "/", "", urlencode(query), ""))


def domain_allowed(url, domains):
    host = (urlparse(url).hostname or "").lower()
    return any(host == d or host.endswith("." + d) for d in domains)


def digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:24]


@dataclass
class Article:
    id: str
    source_id: str
    source_name: str
    region: str
    kind: str
    title: str
    url: str
    published_at: str
    text: str
    evidence_scope: str
    sectors: list[str]
    origin: str = ""
    discovery: dict[str, list[str]] = field(default_factory=dict)

    def to_dict(self):
        return asdict(self)


def feed_entries(raw):
    if b"<!DOCTYPE" in raw.upper() or b"<!ENTITY" in raw.upper():
        raise ValueError("안전하지 않은 XML")
    root = ET.fromstring(raw)
    rows = []
    for item in root.iter():
        if item.tag.split("}")[-1] not in ("item", "entry"):
            continue
        values = {}
        for child in item:
            tag = child.tag.split("}")[-1]
            if tag == "link" and child.attrib.get("rel", "alternate") == "alternate":
                values["link"] = child.attrib.get("href") or child.text or ""
            elif tag == "source":
                values["source_url"] = child.attrib.get("url", "")
            elif tag in ("title", "pubDate", "published", "updated", "description", "summary", "encoded", "content"):
                values[tag] = "".join(child.itertext())
        date = parse_date(values.get("pubDate") or values.get("published") or values.get("updated"))
        title = clean(values.get("title"))
        if not title or not date:
            continue
        try:
            url = canonical_url(values.get("link", ""))
        except ValueError:
            continue
        excerpt = clean(values.get("encoded") or values.get("description") or values.get("summary") or values.get("content"))
        rows.append({"title": title, "url": url, "published": date, "excerpt": excerpt,
                     "source_url": values.get("source_url", "")})
    return rows


class PageParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.meta = {}
        self.jsonld = []
        self._script = None
        self._inside_script = False
        self._p = None
        self.paragraphs = []
        self._ignored = 0

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "meta":
            self.meta[attrs.get("property") or attrs.get("name", "")] = attrs.get("content", "")
        if tag == "script":
            self._inside_script = True
            if attrs.get("type") == "application/ld+json":
                self._script = []
        if tag in ("nav", "footer", "aside", "style"):
            self._ignored += 1
        if tag == "p" and not self._ignored and not self._inside_script:
            self._p = []

    def handle_endtag(self, tag):
        if tag == "script":
            if self._script is not None:
                try:
                    self.jsonld.append(json.loads("".join(self._script)))
                except ValueError:
                    pass
            self._script = None
            self._inside_script = False
        if tag in ("nav", "footer", "aside", "style"):
            self._ignored = max(0, self._ignored - 1)
        if tag == "p" and self._p is not None:
            value = clean(" ".join(self._p))
            if len(value) >= 30:
                self.paragraphs.append(value)
            self._p = None

    def handle_data(self, data):
        if self._script is not None:
            self._script.append(data)
        if self._p is not None and not self._inside_script and not self._ignored:
            self._p.append(data)


def walk_json(value):
    if isinstance(value, dict):
        yield value
        for item in value.values():
            yield from walk_json(item)
    elif isinstance(value, list):
        for item in value:
            yield from walk_json(item)


def article_text(raw_html):
    page = PageParser()
    page.feed(raw_html)
    objects = [obj for block in page.jsonld for obj in walk_json(block)]
    # Never extract a hidden article body behind an explicit paywall marker.
    paywalled = any(str(obj.get("isAccessibleForFree", "")).lower() == "false" for obj in objects)
    description = clean(page.meta.get("og:description") or page.meta.get("description", ""))
    if paywalled:
        return description, "preview"
    bodies = [clean(obj.get("articleBody", "")) for obj in objects if isinstance(obj.get("articleBody"), str)]
    body = max(bodies, key=len, default="")
    if len(body) >= 200:
        return body, "body"
    # Use paragraphs only on pages identified as articles, to avoid navigation text.
    is_article = page.meta.get("og:type") == "article" or any("Article" in str(o.get("@type", "")) for o in objects)
    body = "\n".join(page.paragraphs) if is_article else ""
    if len(body) >= 300:
        return body, "body"
    return description, "preview"


CONSUMER_ANCHORS = (
    "화장품", "뷰티", "스킨케어", "식품", "음식료", "식음료", "음료", "외식", "라면", "제과", "커피", "주류",
    "여행", "관광", "호텔", "항공", "리조트", "레저", "패션", "의류", "면세", "백화점", "편의점", "마트",
    "소매", "유통", "이커머스", "전자상거래", "생활용품", "가구", "가전", "반려동물", "팝업스토어", "매장",
    "소비지출", "소비 지출", "아모레", "에이피알", "삼양식품", "오뚜기", "쿠팡", "테일러메이드", "f&f",
    "beauty", "cosmetic", "skincare", "food", "beverage", "restaurant", "grocery", "supermarket", "coffee",
    "travel", "tourism", "hotel", "airline", "retail", "apparel", "fashion", "luxury", "shopping", "ecommerce",
    "e-commerce", "consumer spending", "nike", "adidas", "lululemon", "sephora", "l'oreal", "unilever", "nestle",
)
FINANCE_TOPICS = r"보험|연금|생보사|금융소비자|은행|대출|annuit|insur|pension|banking|mortgage"


def consumer_in_scope(title, excerpt=""):
    def anchored(text):
        text = text.lower()
        return any(re.search((r"\b" + re.escape(word) + r"\b") if word.isascii() else re.escape(word), text)
                   for word in CONSUMER_ANCHORS)
    if anchored(title):
        return True
    if re.search(FINANCE_TOPICS, title, re.I):
        return False
    return anchored(excerpt)


def keyword_matches(word, text):
    word = word.lower()
    # ASCII boundaries keep AI out of retail, while matching AI반도체 and HBM4.
    if word.isascii():
        suffix = r"(?![a-z])" if word in {"hbm", "ddr", "lpddr"} else r"(?![a-z0-9])"
        return re.search(r"(?<![a-z0-9])" + re.escape(word) + suffix, text.lower()) is not None
    return word in text.lower()


def travel_in_scope(title, excerpt=''):
    text = (title + ' ' + excerpt).lower()
    political = re.search(r'김정은|국빈|정상회담|대통령|president|state visit|summit', text)
    flight = re.search(r'항공|여객기|전용기|노선|flight|airline|aircraft', text)
    commercial = re.search(r'관광객|여객.?수요|운임|예약|항공권|탑승률|매출|취항|touris|passenger demand|ticket|booking|fare|commercial route', text)
    return not (political and flight and not commercial)


def relevant_sectors(title, excerpt, source, config):
    text = (title + " " + excerpt).lower()
    result = []
    for sector in source["sectors"]:
        if sector not in config["sectors"]:
            continue
        if sector == "consumer":
            if consumer_in_scope(title, excerpt):
                result.append(sector)
            continue
        details = config["sectors"][sector]
        if sector == 'travel' and not travel_in_scope(title, excerpt):
            continue
        if details.get('group') == 'consumer' and re.search(FINANCE_TOPICS, title, re.I) and not consumer_in_scope(title):
            continue
        for word in [*details["keywords"], *details.get("companies", [])]:
            if keyword_matches(word, text):
                result.append(sector)
                break
    return result


def candidate_sectors(title, excerpt, source, config):
    # Publisher coverage is a routing envelope, NOT an asserted article classification.
    # Contextual selection must see items even when their headline lacks industry terms.
    if config.get('screening_mode') == 'contextual':
        groups = {config['sectors'][s].get('group') for s in source['sectors'] if s in config['sectors']}
        return [s for s, details in config['sectors'].items() if details.get('group') in groups]
    return relevant_sectors(title, excerpt, source, config)


def merge_candidate(existing, incoming):
    existing.sectors = sorted(set(existing.sectors + incoming.sectors))
    for sector, lanes in incoming.discovery.items():
        existing.discovery[sector] = sorted(set(existing.discovery.get(sector, []) + lanes))
    return existing


def crypto_market_only(article):
    # A precision guard for a known false positive, not a positive sector classifier.
    crypto = re.search(r'비트코인|이더리움|암호화폐|가상자산|가상화폐|bitcoin|ethereum|cryptocurrenc', article.title, re.I)
    if not crypto:
        return False
    commerce = re.search(r'가맹점|백화점|편의점|쇼핑몰|온라인.?쇼핑|의류|화장품|merchant|checkout|retail store|shopping|apparel|cosmetic', article.title, re.I)
    commercial_event = re.search(r'결제|판매|매출|구매|payment|accept|sales|purchase', article.title, re.I)
    return not (commerce and commercial_event)


def origin_for(article):
    text = (article.title + " " + article.text).lower()
    if article.source_id != "reuters" and re.search(r"로이터.{0,20}(인용|보도|통신)|according to reuters|reuters reported|\(reuters\)", text):
        return "wire:reuters"
    if article.source_id == "reuters":
        return "wire:reuters"
    if article.source_id != "yonhap" and ("연합뉴스" in text or "yonhap" in text):
        return "wire:yonhap"
    return "wire:yonhap" if article.source_id == "yonhap" else article.source_id


def choose_candidates(articles, sector, limit, primary_sources=None):
    # Round-robin by outlet and domestic/foreign region prevents one feed flooding context.
    pools = {}
    for article in sorted(articles, key=lambda a: a.published_at, reverse=True):
        if sector in article.sectors:
            pools.setdefault((article.region, article.source_id), []).append(article)
    keys = sorted(pools, key=lambda k: (bool(primary_sources) and k[1] not in primary_sources, k))
    domestic = [key for key in keys if key[0] == "국내"]
    foreign = [key for key in keys if key[0] != "국내"]
    order = []
    for i in range(max(len(domestic), len(foreign), 0)):
        order.extend(group[i] for group in (domestic, foreign) if i < len(group))
    selected = []
    while len(selected) < limit and any(pools.values()):
        for key in order:
            if pools[key] and len(selected) < limit:
                selected.append(pools[key].pop(0))
    return selected


def review_company(article, leaders):
    """Treat brand names and both language variants as a single issuer for sampling."""
    for excerpt in (article.title, article.text[:600]):
        if not excerpt:
            continue
        for aliases in leaders:
            if any(keyword_matches(name, excerpt) for name in aliases):
                return aliases[0]
    return None


def choose_review_candidates(articles, sector, config, primary_sources=None):
    limit = config['max_candidates_per_sector']
    if config.get('screening_mode') != 'contextual':
        return choose_candidates(articles, sector, limit, primary_sources)
    eligible = [a for a in articles if sector in a.sectors]
    details = config['sectors'][sector]
    terms = [*details.get('companies', []), *details.get('keywords', [])]
    buckets = {lane: [] for lane in ('policy', 'industry', 'company', 'specialist', 'context')}
    leaders = details.get('leaders', []) if config.get('scenario_mode') else []
    companies = {}
    background = []
    for article in eligible:
        lanes = article.discovery.get(sector, [])
        leader = review_company(article, leaders) if leaders else None
        if leader:
            # A separate queue per issuer gives thinly covered firms a first pass.
            # Policy announcements also participate in the policy queue.
            companies.setdefault(leader, []).append(article)
            if 'policy' in lanes:
                buckets['policy'].append(article)
            continue
        matched = [lane for lane in buckets if lane in lanes]
        if not matched:
            excerpt = article.title + ' ' + article.text[:600]
            if any(keyword_matches(term, excerpt) for term in terms):
                matched = ['context']
        if matched:
            for lane in matched:
                buckets[lane].append(article)
        else:
            background.append(article)

    queues = [iter(choose_candidates(rows, sector, len(rows), primary_sources))
              for rows in (*buckets.values(), *companies.values())]
    focused, seen = [], set()
    while queues and len(focused) < limit:
        remaining = []
        for queue in queues:
            article = next((a for a in queue if a.url not in seen), None)
            if article is not None:
                focused.append(article)
                seen.add(article.url)
                remaining.append(queue)
        queues = remaining
    # Leave room for unexpected stories with no retrieval signal. Do not pad a
    # thin sector with the same general wires and official notices as its peers.
    slots = min(limit, max(1, limit // 8, limit - len(focused)))
    exploration, per_source = [], {}
    queues = []
    for official in (False, True):
        group = [a for a in background if (a.kind == 'official') == official]
        queues.append(choose_candidates(group, sector, len(group), primary_sources))
    for pair in zip_longest(*queues):
        for article in pair:
            if article is None or article.url in seen or per_source.get(article.source_id, 0) >= 2:
                continue
            exploration.append(article)
            per_source[article.source_id] = per_source.get(article.source_id, 0) + 1
            seen.add(article.url)
            if len(exploration) == slots:
                break
        if len(exploration) == slots:
            break
    sampled = focused[:limit - len(exploration)] + exploration
    scores = config.get('news_scores', {}).get(sector, {})
    if not scores:
        return sampled
    # Keep discovery room for unexpected, unclassified events. All remaining
    # priority titles are reviewed separately, even beyond this model input limit.
    priority = sorted((a for a in eligible if a.id in scores),
                      key=lambda a: (scores[a.id], a.published_at), reverse=True)
    picked = priority[:max(1, limit // 2)]
    return list({a.id: a for a in [*picked, *sampled, *priority]}.values())[:limit]


def validate_issues(raw, articles, sector, config, diagnostics=None):
    if not isinstance(raw, dict) or not isinstance(raw.get('issues'), list):
        raise ValueError('AI 요약 결과의 issues 목록 형식 오류')
    lookup = {a.id: a for a in articles}
    accepted, rejected = [], 0
    for index, issue in enumerate(raw.get("issues", []), 1):
        try:
            if (not isinstance(issue, dict) or type(issue.get('importance')) is not int
                    or not 1 <= issue['importance'] <= 5
                    or issue.get('comparison', 'single') not in ('single', 'same_fact', 'related', 'conflict')
                    or not isinstance(issue.get('evidence'), list) or len(issue['evidence']) > 6
                    or not isinstance(issue.get('summary_ko'), list)):
                raise ValueError('요약 필드 누락 또는 형식 오류')
            title = clean(issue["title_ko"])
            if not title or len(title) > 200 or not re.search(r"[가-힣]", title):
                raise ValueError("한국어 제목 필요")
            if int(issue["importance"]) < config["min_importance"]:
                continue
            evidence = []
            for item in issue["evidence"]:
                if item['article_id'] not in lookup:
                    raise ValueError('입력 목록에 없는 기사 ID')
                article = lookup[item["article_id"]]
                if sector not in article.sectors:
                    raise ValueError("분야가 다른 기사")
                quote = clean(item["quote"])
                if len(quote) < 12 or quote not in clean(article.title + " " + article.text):
                    raise ValueError("원문에 없는 근거")
                evidence.append((article, quote, clean(item.get("origin_group", ""))))
            if not evidence:
                raise ValueError("근거 없음")
            unique = {a.id: a for a, _, _ in evidence}
            lines = [clean(x) for x in issue.get("summary_ko", [])]
            if not 1 <= len(lines) <= 3 or any(not re.search(r"[가-힣]", line) or len(line) > 450 for line in lines):
                raise ValueError("요약 형식 오류")
            is_consumer = sector == "consumer" or config['sectors'][sector].get('group') == 'consumer'
            if is_consumer and all(crypto_market_only(a) for a in unique.values()):
                raise ValueError('소비재와 무관한 가상자산 시황')
            if config.get('screening_mode') == 'contextual':
                if issue.get('event_type') not in ('company', 'industry', 'demand', 'policy'):
                    raise ValueError('사업 관련성 검토 누락')
                scope_quote = clean(issue.get('scope_quote', ''))
                if len(scope_quote) < 12 or not any(scope_quote in clean(a.title + ' ' + a.text) for a in unique.values()):
                    raise ValueError('사업 관련성 근거 확인 실패')
                stages = ('not_policy', 'proposal', 'committee', 'one_chamber', 'both_chambers',
                          'enacted', 'effective', 'regulatory_proposal', 'regulatory_final', 'court', 'unclear')
                if issue.get('policy_stage') not in stages:
                    raise ValueError('정책 진행 단계 검토 누락')
                if (issue['event_type'] == 'policy') == (issue['policy_stage'] == 'not_policy'):
                    raise ValueError('정책 진행 단계 검토 누락')
            if is_consumer and re.search(FINANCE_TOPICS, title, re.I) and not consumer_in_scope(title):
                raise ValueError("금융소비자 이슈 제외")
            if sector == "consumer" and not consumer_in_scope(title, " ".join(lines)):
                raise ValueError("소비재 범위 밖 이슈")
            if sector == 'travel' and not travel_in_scope(title, ' '.join(lines)):
                raise ValueError('여행업과 무관한 정치행사 이동')
            if all(a.evidence_scope == "headline" for a in unique.values()):
                lines = ["기사 제목만 확보되어 본문 요약과 내용 대조는 생략했습니다."]
                label = "제목만 확인"
            else:
                # Count only actually read substantive evidence. A model's guessed URL is never used.
                substantial = [(a, q, group) for a, q, group in evidence if a.evidence_scope in ("body", "feed_excerpt") and len(a.text) >= 80 and q not in clean(a.title)]
                origins = {a.origin or origin_for(a) for a, _, _ in substantial}
                groups = {group for _, _, group in substantial if group}
                explicit = issue.get("comparison") == "same_fact"
                same_text = len({digest(clean(a.text).lower()) for a, _, _ in substantial}) < len(substantial)
                if explicit and any(a.kind == "official" for a, _, _ in substantial) and any(a.kind == "media" for a, _, _ in substantial):
                    label = "공식 원문 대조·자동"
                elif explicit and len(origins) >= 2 and len(groups) >= 2 and not same_text:
                    label = "복수 출처 대조·자동"
                elif issue.get("comparison") == "conflict":
                    label = "출처 간 내용 불일치"
                elif len(unique) >= 2:
                    label = "관련 보도·독립 확인 미충족"
                else:
                    label = "단일 출처"
            accepted.append({"sector": sector, "title": title, "summary": lines, "label": label,
                             "importance": int(issue["importance"]),
                             "evidence": [{"article_id": a.id, "quote": q, "origin_group": group} for a, q, group in evidence],
                             "comparison": issue.get("comparison", "single"),
                             "article_ids": sorted(unique),
                             "sources": [{"id": a.source_id, "name": a.source_name, "region": a.region, "url": a.url, "published_at": a.published_at,
                                          "scope": a.evidence_scope} for a in unique.values()]})
            if isinstance(issue.get('repair_ref'), str) and re.fullmatch(r'repair-\d+', issue['repair_ref']):
                accepted[-1]['repair_ref'] = issue['repair_ref']
            if config.get('screening_mode') == 'contextual':
                accepted[-1].update({k: issue[k] for k in ('event_type', 'scope_quote', 'policy_stage')})
        except (KeyError, ValueError, TypeError, AttributeError) as error:
            rejected += 1
            if diagnostics is not None:
                # Fixed reason labels only; never log arbitrary provider text or source content.
                reasons = {'한국어 제목 필요', '분야가 다른 기사', '원문에 없는 근거', '근거 없음',
                           '요약 형식 오류', '금융소비자 이슈 제외', '소비재 범위 밖 이슈', '입력 목록에 없는 기사 ID',
                           '여행업과 무관한 정치행사 이동', '소비재와 무관한 가상자산 시황',
                           '사업 관련성 검토 누락', '사업 관련성 근거 확인 실패', '정책 진행 단계 검토 누락'}
                reason = str(error) if str(error) in reasons else '요약 필드 누락 또는 형식 오류'
                diagnostics.append({'sector': sector, 'issue_index': index, 'reason': reason})
    accepted.sort(key=lambda x: x["importance"], reverse=True)
    return accepted[:config.get("max_issues_per_sector")], rejected


def diversify_issues(issues, limit):
    """Prefer another qualified outlet/region at equal importance; never invent coverage."""
    pending = list(issues)
    selected, used_sources, used_regions = [], set(), set()
    while pending and (limit is None or len(selected) < limit):
        def priority(item):
            names = {source['name'] for source in item['sources']}
            regions = {source.get('region', '') for source in item['sources']}
            checked = item['label'] in ('복수 출처 대조·자동', '공식 원문 대조·자동')
            return (item['importance'], checked, bool(regions - used_regions), bool(names - used_sources))
        item = max(pending, key=priority)
        pending.remove(item)
        selected.append(item)
        used_sources.update(source['name'] for source in item['sources'])
        used_regions.update(source.get('region', '') for source in item['sources'])
    return selected


def edition_date(report):
    try:
        date = datetime.fromisoformat(report['date']).strftime('%y.%m.%d')
    except ValueError:
        date = report['date']
    edition = {'오전판': '오전', '저녁판': '오후'}.get(report.get('edition'), report.get('edition', ''))
    return (date + ' ' + edition).strip()


def compact_window(report):
    # The exact half-open timestamps remain in report.json; show a concise reading window.
    return report['window_label'].replace(' KST (종료 시각 미포함)', ' · KST').replace(' ~ ', ' → ')


def sector_outcome(report, sector):
    count = sum(i['sector'] == sector for i in report['issues'])
    progress = report.get('sector_progress', {}).get(sector, {})
    reviewed = progress.get('reviewed')
    if reviewed is None and sector in report.get('input_source_stats', {}):
        reviewed = sum(x['candidates'] for x in report['input_source_stats'][sector].values())
    prefix = f'검토 {reviewed}건 · ' if reviewed is not None else ''
    if sector in report.get('sector_errors', {}):
        reason = report['sector_errors'][sector]
        label = next((v for k, v in [('연결 확인 실패', '기사 연결 검증 미완료'),
                                      ('근거 검증 실패', '원문 근거 검증 미완료'),
                                      ('정보원 수집 실패', '정보원 수집 실패'),
                                      ('HTTP 503', 'Gemini 일시 장애'), ('HTTP 429', 'Gemini 사용 한도')]
                      if k in reason), '')
        return prefix + (f'선정 {count}건 · ⚠️ 일부 처리 오류' if count else '⚠️ 처리 오류') + (f' ({label})' if label else '')
    review = report.get('semantic_reviews', {}).get(sector, {}).get('selection')
    if review is not None and reviewed is not None:
        relevant = len(set(review['relevant_ids']))
        review_count = f'AI 관련 판정 {relevant}'
        if review.get('partial_metadata'):
            review_count = f'확인된 관련 기사 {relevant}건' if relevant else '관련 기사 수 미확인'
        return (f"입력 기사 {reviewed} · {review_count} · "
                f"초안 {progress.get('drafts', 0)} · 선정 {count}건")
    if count:
        return prefix + f'선정 {count}건'
    excluded = sum(x['sector'] == sector for x in report.get('filtered_issues', []))
    if excluded:
        result = f'선정 0건 · 검수 제외 {excluded}건'
    elif progress.get('duplicates_removed'):
        result = '선정 0건 · 다른 부문과 중복 제외'
    elif progress.get('limit_removed'):
        result = '선정 0건 · 편성 상한으로 제외'
    elif reviewed == 0:
        result = '신규 후보 없음' if progress.get('collected', 0) else '후보 미확보'
    elif progress.get('drafts'):
        result = '선정 0건 · 최종 검수 후 미선정'
    elif reviewed is not None:
        result = '선정 0건 · 검토 후 미선정'
    else:
        result = '선정 0건 · 상세 기록 없음'
    return prefix + result


def render_overview(report, config, failed_core):
    title = '보충 브리핑' if report.get('supplemental') else '산업 브리핑'
    lines = [f"<b>🗞️ {title} / {html.escape(edition_date(report))}</b>",
             '🕒 ' + html.escape(compact_window(report)),
             f"\n{len(config['sectors'])}개 부문 · 선정 이슈 {len(report['issues'])}건"]
    previous_group = None
    for sector, details in config['sectors'].items():
        group = details.get('group')
        if group != previous_group:
            lines.append('\n<b>' + html.escape(config['groups'][group]['name']) + '</b>')
            previous_group = group
        name = (details.get('icon', '') + ' ' + details['name']).strip()
        outcome = sector_outcome(report, sector)
        target = report.get('coverage_targets', {}).get(sector, {})
        if target.get('shortfall') and sector not in report.get('sector_errors', {}):
            explanations = {'processing_failed': '처리 오류', 'candidate_shortage': '후보 부족',
                            'validation_filtered': '근거·범위 검수 제외', 'deduplicated': '중복 제외',
                            'few_relevant': '관련 기사 부족', 'no_material_update': '신규 사업·정책 변화 미확인',
                            'duplicate_events': '동일 사건 보도', 'insufficient_evidence': '확인 근거 부족',
                            'selected_below_target': '선정 목표 미달'}
            outcome += ' · 목표 ' + str(target['target_min']) + '~' + str(target['target_max']) + '건 / ' + explanations.get(target['reason'], '목표 미달')
        lines.append(html.escape(name) + ' — ' + html.escape(outcome))
    lines.append('\n미선정·후보 미확보는 해당 산업에 뉴스가 없다는 뜻이 아닙니다.')
    if config.get('screening_mode') == 'contextual':
        lines.append('부문별 3~5건 목표 · 실제 사업·정책 내용으로 선정 · 부족분은 오래된 기사나 무관한 뉴스로 채우지 않습니다.')
    recovery = report.get('audit_recovery', [])
    if recovery:
        lines.append(f"발송 전 추가 검수 · 확인 {sum(r['verified'] for r in recovery)}건 · 제외 {sum(r['discarded'] for r in recovery)}건")
    filtered = report.get('filtered_issues', [])
    if filtered:
        lines.append(f'검수에서 초안 {len(filtered)}건을 제외했습니다. 검증을 통과한 이슈만 제공합니다.')
    if failed_core:
        lines.append('⚠️ 일부 기본 매체 수집 실패: ' + html.escape(', '.join(failed_core)))
    if not report['issues'] and not report.get('sector_errors'):
        lines.append('확보한 기사 중 선정 기준을 충족한 신규 이슈가 없습니다.')
    return '\n'.join(lines)


def compact_quality_notes(warnings):
    notes = []
    for warning in warnings:
        if '복수·공식 출처 대조 조건' in warning:
            note = '복수·공식 출처 대조 미충족'
        elif '해외 후보를 검토했지만' in warning:
            note = '해외 후보 검토·최종 미선정'
        else:
            note = warning
        if note not in notes:
            notes.append(note)
    return notes


def render_messages(report, config):
    messages = []
    coverage = report["coverage"]
    failed_core = [x["name"] for x in coverage if x["status"] == "failed" and not x.get("supplemental")]
    modern = bool(config.get('groups'))
    if modern:
        messages.append(render_overview(report, config, failed_core))
    elif failed_core:
        messages.append("⚠️ 오늘 일부 기본 매체의 기사 수집을 완료하지 못했습니다: " + ", ".join(failed_core) + ". 아래 내용은 확보된 출처 기준입니다.")
    filtered = report.get('filtered_issues', [])
    if filtered and not modern:
        messages.append(f"검수 안내: 근거 부족·중복·범위 밖 등의 사유로 초안 {len(filtered)}건을 제외했습니다. 검증을 통과한 이슈만 제공합니다.")
    for sector, details in config["sectors"].items():
        sector_issues = [x for x in report['issues'] if x['sector'] == sector]
        if config.get('groups') and not sector_issues and sector not in report.get('sector_errors', {}):
            continue
        if modern:
            name = (details.get('icon', '') + ' ' + details['name']).strip()
            header = f"<b>{html.escape(name)} / {html.escape(edition_date(report))}</b>\n🕒 {html.escape(compact_window(report))}\n"
        else:
            edition = (' · ' + report['edition']) if report.get('edition') else ''
            header = f"<b>{html.escape(details['name'])} | {html.escape(report['date'] + edition)}</b>\n집계 {html.escape(report['window_label'])}\n"
        if report.get('supplemental'):
            header += "실패 분야 보충본\n"
        warnings = report.get('quality_warnings', {}).get(sector, [])
        if not modern:
            for warning in warnings:
                header += "⚠️ " + html.escape(warning) + "\n"
        blocks = []
        for i, issue in enumerate([x for x in report["issues"] if x["sector"] == sector], 1):
            lines = [f"\n<b>{i}. {html.escape(issue['title'])}</b>", f"[{html.escape(issue['label'])}]"]
            if issue.get('event_type') == 'policy':
                stages = {'proposal': '법안 발의·제안', 'committee': '위원회 단계', 'one_chamber': '한쪽 의회 통과',
                          'both_chambers': '양원 통과', 'enacted': '법률 성립', 'effective': '시행',
                          'regulatory_proposal': '규칙안·의견 수렴', 'regulatory_final': '규제기관 최종 결정',
                          'court': '법원 판단', 'unclear': '세부 진행 단계 미확인'}
                lines.append('🏛️ ' + stages.get(issue.get('policy_stage'), '진행 단계 미확인') + ' · 기사 기준')
            lines.extend("• " + html.escape(x) for x in issue["summary"])
            for source in issue["sources"][:3]:
                lines.append(('↗ ' if modern else '') + f'<a href="{html.escape(source["url"], quote=True)}">{html.escape(source["name"])}</a>')
            blocks.append("\n".join(lines))
        if blocks and sector in report.get('sector_errors', {}):
            blocks.append('\n⚠️ 이 부문의 일부 초안은 검증을 완료하지 못해 제외했습니다. retry_failed로 보충할 수 있습니다.')
        if not blocks:
            if sector in report.get("sector_errors", {}):
                reason = report['sector_errors'][sector]
                brief = 'AI 서비스 일시 오류' if 'HTTP 503' in reason else '수집·요약 오류'
                blocks = ["\n⚠️ " + brief + ": 오늘 이 분야의 처리를 완료하지 못했습니다. 뉴스가 없다는 뜻은 아닙니다.\n"
                          + "복구 후 " + ('retry_failed' if config.get('groups') else ('retry_ai' if sector == 'ai' else 'retry_consumer')) + " 모드로 실패 분야만 보충할 수 있습니다."]
            else:
                blocks = ["\n확보한 기사 중 선정 기준을 충족한 신규 이슈가 없습니다."]
        if modern and warnings:
            blocks.append('\nℹ️ ' + html.escape(' · '.join(compact_quality_notes(warnings))))
        current = header
        for block in blocks:
            for line in block.split("\n"):
                if len(line) > 3400:
                    raise ValueError("출처 링크 또는 한 문장이 너무 깁니다")
                if len(current + line) + 1 > 3800:
                    messages.append(current)
                    current = header + "(계속)\n"
                current += line + "\n"
        messages.append(current)
    return messages
