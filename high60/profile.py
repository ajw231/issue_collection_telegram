"""Resolve issuer pages and product/customer context without relying on model memory."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from html.parser import HTMLParser
import json
import re

from .evidence import clean
from .market import limited_get

SITE = "https://ajw231.github.io/stock_screener_kr/"
SNAP = SITE + "data/snapshots/live-{}.json"
OVERVIEW = "https://navercomp.wisereport.co.kr/company/c1010001.aspx?cmp_cd={}"


@dataclass(frozen=True)
class Profile:
    industry: str
    products: str
    buyers: str
    url: str
    notes: str = ""
    source: str = ""


class SummaryParser(HTMLParser):
    """Only read the company summary, never ads, scripts or board posts."""
    def __init__(self):
        super().__init__()
        self.depth = 0
        self.wrapper = ""
        self.paragraphs = []
        self.item = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if not self.depth and (attrs.get("id") == "cmp_comment" or
                               "cmp_comment" in (attrs.get("class") or "").split()):
            self.wrapper = tag
            self.depth = 1
        elif self.depth and tag == self.wrapper:
            self.depth += 1
        elif self.depth and tag == "li":
            self.item = []

    def handle_data(self, data):
        if self.item is not None:
            self.item.append(data)

    def handle_endtag(self, tag):
        if self.depth and tag == "li" and self.item is not None:
            self.paragraphs.append(clean("".join(self.item), 240))
            self.item = None
        if tag == self.wrapper and self.depth:
            self.depth -= 1


def company_summary(raw):
    try:
        page = raw.decode("utf-8")
    except UnicodeDecodeError:
        page = raw.decode("cp949", errors="replace")
    parser = SummaryParser()
    parser.feed(page)
    return clean(" ".join(parser.paragraphs[:3]), 600)


# These are indicative end markets, never a claim of a sale or a customer relationship.
COMPONENTS = r"(?:HBM|DRAM|DDR\d?|낸드|반도체).{0,18}(?:장비|소재|검사|테스트|소켓|공정용|세정|공급장치|부품|본더|검사용)"
END_MARKETS = [
    (COMPONENTS, "반도체 제조·패키징 업체"),
    (r"디스플레이.{0,15}(장비|소재|검사|부품)|OLED 소재", "디스플레이 패널 제조사"),
    (r"전지.{0,12}(장비|소재|검사)|배터리.{0,12}(장비|소재|검사)", "배터리 셀 제조사"),
    (r"HBM|서버용? ?DDR|DRAM|낸드플래시", "서버·PC 제조사, 클라우드 사업자"),
    (r"반도체.{0,12}(장비|소재|가스|검사|소켓|부품)|웨이퍼|포토레지스트", "반도체 제조·패키징 업체"),
    (r"인쇄회로|PCB|패키지기판|전자부품", "전자기기·모듈 제조사"),
    (r"발전기|변압기|차단기|배전반|전력케이블", "전력회사, 발전·산업설비 사업자"),
    (r"양극재|음극재|분리막|전해액|배터리소재", "배터리 셀 제조사"),
    (r"이차전지|배터리|2차전지", "완성차 업체, 에너지저장장치 사업자"),
    (r"화장품.{0,15}(ODM|OEM|위탁|용기|원료)", "화장품 브랜드·제조사"),
    (r"화장품|스킨케어", "뷰티 유통사, 소비자"),
    (r"자동차.{0,15}부품|차량용", "완성차·자동차 부품사"),
    (r"의료기기|진단기기|의료용 기기", "병·의원, 의료기기 유통사"),
    (r"의약품|제약", "의약품 유통사, 병·의원, 약국"),
    (r"선박엔진|선박용|조선기자재", "조선소, 선박 운영사"),
    (r"건조업|선박 건조", "해운사, 선주"),
    (r"방산|유도무기", "국방 당국, 방위산업체"),
    (r"식품|음료|의류|신발", "소매·유통사, 소비자"),
    (r"엔터테인먼트|음반|영상 콘텐츠", "콘텐츠 유통사, 플랫폼, 소비자"),
    (r"기업용 소프트웨어|시스템 통합|정보보안", "기업·공공기관 IT 부문"),
    (r"통신장비|기지국|광통신", "통신사, 통신망 구축 사업자"),
    (r"건설기계|굴착기|중장비", "건설·장비 임대사"),
    (r"철근|시멘트|레미콘|건축자재", "건설사, 건축자재 유통사"),
    (r"산업용 로봇|공장자동화|공작기계", "제조사, 생산설비 구축 업체"),
    (r"원단|직물|섬유 원사", "의류·섬유 가공업체"),
    (r"온라인게임|모바일게임|모바일 게임", "게임 이용자, 퍼블리셔"),
    (r"여행업|여행상품|호텔업", "여행객, 기업·단체 고객"),
    (r"화물운송|해상 운송|창고업", "화주, 물류 사업자"),
    (r"은행|보험업|증권업", "개인·법인 금융 고객"),
]


def infer_buyers(text):
    return next((label for pattern, label in END_MARKETS if re.search(pattern, text, re.I)), "")


def profile_for(h, info, snapshot, notes, day):
    company = snapshot.get("company") or {}
    confirmed = company.get("ticker") == h.code and company.get("market") == h.market
    if not confirmed:
        snapshot = {}
    url = SITE + f"?mode=live&ticker={h.code}&view=dashboard" if confirmed else ""
    profile = snapshot.get("profile") or {}
    kind = (info.get("sector") or "").strip()
    industry = h.group if not kind or kind == h.group else f"{h.group} · {kind}"
    base = (info.get("products") or "").strip()
    if base in ("-", "해당없음"):
        base = ""
    products = base
    context = []
    if profile.get("sourceKind") != "listing_metadata":
        context.append(clean(profile.get("summary"), 260))
        descriptions = [clean(v.get("description"), 100) for v in profile.get("businesses", [])
                        if v.get("description")]
        if descriptions:
            products = " / ".join(descriptions[:3])
    mix = snapshot.get("annualRevenueMix") or {}
    periods = [p for p in mix.get("periods", []) if p.get("dimension") == "product"
               and p.get("sourceUrl") and (p.get("periodEnd") or "9999").replace("-", "") < day
               and (p.get("asOf") or "").replace("-", "")[:8] <= day]
    if periods:
        period = max(periods, key=lambda p: p["year"])
        names = [v["name"] for v in period.get("items", []) if v.get("name") not in
                 (None, "", "기타", "기타제품", "기타 품목", "합계")]
        if names:
            context.append("주요 제품 " + ", ".join(names[:4]))
            if not products:
                products = ", ".join(names[:4])
    if not products:
        products = "공개 제품 정보 미확인"
    context.append(notes)
    context = clean(" ".join(context), 900)
    buyers = infer_buyers(products + " " + industry)
    if h.group == "반도체" and re.search(COMPONENTS, products, re.I):
        industry = "반도체 · 장비·소재·부품"
    elif h.group == "반도체" and re.search("DRAM|HBM|낸드플래시", products, re.I):
        industry = "반도체 · 메모리"
    return Profile(clean(industry, 58), clean(products, 104), buyers, url,
                   context, OVERVIEW.format(h.code) if notes else "")


def resolve(h, info, day):
    try:
        snap = json.loads(limited_get(SNAP.format(h.code)))
    except (OSError, ValueError):
        snap = {}
    try:
        notes = company_summary(limited_get(OVERVIEW.format(h.code)))
    except (OSError, ValueError):
        notes = ""
    try:
        return profile_for(h, info, snap, notes, day)
    except (KeyError, TypeError, ValueError, AttributeError):
        return profile_for(h, info, {}, notes, day)


def profiles(highs, companies, day):
    with ThreadPoolExecutor(max_workers=4) as pool:
        return dict(pool.map(lambda h: (h.code, resolve(h, companies[h.code], day)), highs))
