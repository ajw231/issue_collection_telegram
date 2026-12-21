"""Conservative headline triage. A zero score leaves ordinary semantic review available."""
from functools import lru_cache
import re
from unicodedata import normalize

from .core import crypto_market_only, travel_in_scope
from .coverage import TOPICS


# Signals strong enough to identify a business without requiring a watchlisted issuer.
SUBJECT = {
    'ai_cloud': r'생성형\s*ai|인공지능\s*모델|클라우드|gpu\s*임대|챗봇|ai\s*(모델|에이전트|인프라)|\b(aws|neocloud|cloud computing|cloud revenue|ai models?|gpu rental|hyperscalers?)\b',
    'compute_foundry': r'파운드리|시스템반도체|ai\s*(반도체|칩)|반도체\s*수출|(?<![a-z])(gpus?|asic|tpus?|cpus?)(?![a-z])|\b(foundr(y|ies)|ai chips?|semiconductors?)\b',
    'memory': r'디램|낸드|메모리\s*반도체|서버용?\s*메모리|(?<![a-z])(hbm\d*e?|[glp]*ddr\d*x?|dram|nand|essd|ssd|memory chips?)(?![a-z])',
    'components': r'반도체\s*(장비|소재|테스트|패키징)|반도체용?\s*기판|패키지기판|유리기판|테스트\s*소켓|(?<![a-z])(cowos|fc-?bga|euv|pcb|chip packaging|wafer fab equipment)(?![a-z])',
    'infrastructure': r'데이터\s*센터|액체\s*냉각|수랭식|광모듈|광통신|ai\s*서버|\b(data[- ]?cent(er|re)s?|liquid cooling|optical transceivers?|ai servers?|server racks?)\b',
    'power': r'변압기|변전소|차단기|계통\s*접속|송전|배전망|전력(망|기기)|초고압|전선\s*수주|\b(ferc|power grids?|interconnection|substations?|transmission lines?|switchgear|electric utilities|transformers?)\b',
    'generation': r'발전소|원자력|(?<!기)원전|가스\s*터빈|전력\s*구매\s*계약|용량\s*경매|해상풍력|태양광\s*발전|\b(power plants?|nuclear power|gas turbines?|capacity auctions?|power purchase agreements?|offshore wind|solar farms?)\b',
    'batteries': r'(?<![a-z])b?ess(?![a-z])|메가팩|(?:전력|에너지)\s*저장|계통용\s*배터리|\b(megapack|grid[- ]scale batteries|energy storage|battery storage)\b',
    'beauty': r'화장품|뷰티|스킨케어|메이크업|\b(cosmetics?|beauty brands?|skincare|makeup)\b',
    'food': r'음식료|식음료|식품|라면\s*(수출|판매)|외식업|k-?푸드|\b(food exports?|packaged food|beverages?|instant noodles|restaurant chains?)\b',
    'retail': r'의류|패션|백화점|편의점|대형마트|이커머스|소매판매|온라인\s*쇼핑|\b(apparel|fashion|retail (stores?|sales|chains?)|e-commerce|supermarkets?)\b',
    'travel': r'항공사|항공권|여객\s*수요|방한객|관광객|관광수입|여행사|객실|호텔|카지노|면세점|\b(airlines?|hotels?|touris[tm]s?|airfares?|casinos?|revpar)\b',
    'entertainment': r'콘서트|월드투어|공연\s*(티켓|매출)|음반|음원|영화\s*관객|박스오피스|ott\s*가입|\b(box office|concerts?|streaming subscribers|album sales|world tours?)\b',
}
SUBJECT = {key: re.compile(value, re.I) for key, value in SUBJECT.items()}
STRUCTURAL = re.compile(
    r'법안.{0,15}(통과|가결|서명)|법률.{0,8}(공포|시행)|수출\s*(금지|통제\s*시행)|인수합병|공장\s*폐쇄|사업\s*철수|'
    r'\b(enacted|signed into law|passes (a |the )?bill|export ban|merger|plant closure|permanently shut)', re.I)
MAJOR = re.compile(
    r'실적|영업이익|가이던스|설비\s*투자|증설|감산|수주(?!일)|발주|공급\s*계약|계약\s*(해지|취소|체결)|생산\s*중단|'
    r'법안|발의|규제|인허가|허가\s*승인|수출\s*(제한|통제)|세액공제|관세|입찰|낙찰|인수\s*(계약|확정)|자금\s*조달|'
    r'\b(earnings|guidance|operating profit|capex|capital (spending|expenditure)|backlog|capacity expansion|'
    r'production cuts?|contracts?|supply agreements?|wins? (?:a |an )?.{0,28}order|bill|legislation|tax credits?|'
    r'export (controls?|restrictions?)|tariffs?|permits?|approv(?:es|ed|al)|auctions?|funding round)\b', re.I)
UPDATE = re.compile(
    r'재주문|신규\s*고객|입점|출점|영업\s*개시|신규\s*취항|증편|운항\s*중단|준공|양산|가동\s*개시|인증\s*(통과|획득)|'
    r'공급사\s*(선정|진입)|가격\s*(인상|인하)|리콜|출하\s*(지연|개시)|결제\s*도입|매진|판매\s*중단|'
    r'\b(reorders?|store openings?|new routes?|starts? production|mass production|certified|price (hikes?|cuts?)|'
    r'recalls?|sold out|shipment delays?|opens? (?:its |a )?(?:first |new )?(?:factory|store|plant))\b', re.I)
METRIC = re.compile(
    r'매출|판매|재고|수출|예약|구독|이용량|방문객|관객|관광객|운임|점유율|가격|판가|단가|계약가|현물가|출하|수율|'
    r'가동률|수요|생산량|납기|탑승률|객단가|거래액|티켓|가입자|(?<![a-z])(sales|revenue|inventor(?:y|ies)|exports?|'
    r'bookings?|subscribers?|passengers?|shipments?|demand|occupancy|prices?|utili[sz]ation|lead times?|market share)\b', re.I)
MOVEMENT = re.compile(
    r'\d[\d,.]*\s*(%|조|억|만|달러|원|명|개|대|석|장|배|개월|주|[gmt]w|million|billion)|[$€₩]\s*\d|'
    r'증가|감소|급증|급감|반등|사상\s*최대|돌파|인상|인하|상승|하락|상향|하향|최고치|'
    r'\b(grow|grew|rise|rose|fall|fell|slip|declin|surge|jump|drop|record high|slow|cut|double|rebound|plunge)', re.I)


def _title(article):
    return normalize('NFKC', article.title).strip().lower()


@lru_cache(maxsize=256)
def _issuer(names):
    # ASCII abbreviations and short Korean names must not match the middle of words.
    return re.compile(r'(?<![a-z0-9가-힣])(?:' + '|'.join(re.escape(n) for n in names) +
                      r')(?![a-z0-9]|[가-힣]{2,})', re.I)


def out_of_scope(article, sector, cfg):
    """Veto explicit mismatches, leaving unfamiliar events for semantic review."""
    title = _title(article)
    if sector in TOPICS['consumer'][1] and crypto_market_only(article):
        return True
    if sector == 'travel' and not travel_in_scope(title, article.text[:300]):
        return True
    if sector in TOPICS['ai'][1] and re.search(
            r'스마트\s*워치|스마트폰|tv용|lcd|oled|디스플레이|마이크로\s*led|smartwatch|smartphone|tv panels?|'
            r'차량용\s*반도체|자동차용\s*칩|automotive chips?|food packaging|식품\s*포장', title):
        if not re.search(r'데이터\s*센터|서버|hbm|dram|낸드|파운드리|gpu|ai\s*반도체|data cent(er|re)|foundry|server', title):
            return True
    if sector == 'power' and re.search(r'변압기\s*화재|일시\s*정전|transformer fire|ai transformers?|transformer (model|architecture)|트랜스포머\s*(모델|구조)', title):
        if not re.search(r'대규모|광역|전국|생산\s*중단|망\s*투자|grid investment|regional blackout', title):
            return True
    if sector == 'batteries' and not SUBJECT[sector].search(title) and re.search(r'전기차|차량용|electric vehicles?|\bev\b', title):
        return True
    noise = re.search(r'목표주가|주가|특징주|신고가|급등주|수상|시상식|경품|증정|할인행사|기획전|프로모션|'
                      r'\b(stock price|shares|price target|giveaway|awards?|promotion|limited-time offer)\b', title)
    substantive = (MAJOR.search(title) or STRUCTURAL.search(title) or UPDATE.search(title)
                   or re.search(r'매출|판매량|수출|출하|수요|revenue|\b(demand|unit sales|shipments)\b', title))
    return bool(noise and not substantive)


def news_priority(article, sector, cfg):
    """Require both a plausible subject and a material event in the actual headline."""
    if sector not in SUBJECT or sector not in article.sectors or out_of_scope(article, sector, cfg):
        return 0
    title = _title(article)
    if not SUBJECT[sector].search(title):
        if sector == 'batteries':
            return 0  # An EV maker alone does not establish a grid storage event.
        leaders = cfg['sectors'][sector].get('leaders', [])
        names = tuple(alias for row in leaders for alias in row if alias)
        if not names or not _issuer(names).search(title):
            return 0
        if re.search(r'아마존|amazon|삼성전자|lg전자|samsung electronics|lg electronics|walt disney|메타|네이버', title):
            if not re.search(r'실적|가이던스|설비\s*투자|earnings|guidance|capex|반도체', title):
                return 0
    if STRUCTURAL.search(title):
        return 5
    if MAJOR.search(title):
        return 4
    if UPDATE.search(title) or (METRIC.search(title) and MOVEMENT.search(title)):
        return 3
    return 0
