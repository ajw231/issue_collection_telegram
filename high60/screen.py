"""Pure breakout and cross-sector calculations. All dates are KRX session keys."""
from collections import Counter
from dataclasses import dataclass
from datetime import date, timedelta
import re

# Use one stable category per issuer for every day of a given comparison.
OVERRIDES = {
    "반도체": "005930 000660 042700 058470 403870 000990 039030 240810 036930 095340 084370 039440 089030 319660 357780 232140 033640",
    "전력기기": "298040 267260 010120 103590 062040 229640 001440 006260 033100",
    "화장품": "257720 090430 192820 161890 278470 237880 018290 003350 241710 114840",
    "기판·PCB": "222800 007660 356860 007810 090460",
    "이차전지": "373220 006400 247540 086520 003670 066970 278280",
    "방산·항공": "012450 079550 064350 047810 272210 103140",
    "조선": "009540 329180 010140 042660 082740",
    "미용의료": "214450 145020 214150",
    "인터넷": "035420 035720",
    "엔터": "352820 041510 035900 122870",
}
BY_CODE = {code: key for key, codes in OVERRIDES.items() for code in codes.split()}
PRODUCTS = [
    ("화장품", r"화장품|스킨케어|화장용품"),
    ("기판·PCB", r"인쇄회로기판|P\.?C\.?B\b|패키지기판"),
    ("반도체", r"반도체|웨이퍼|파운드리|낸드플래시|메모리칩"),
    ("전력기기", r"변압기|배전반|고압차단기|초고압케이블|전력기기|전력케이블"),
    ("이차전지", r"이차전지|2차전지|배터리|양극재|음극재|전해액|리튬전지"),
    ("방산·항공", r"방산|항공기엔진|항공기부품"),
    ("조선", r"선박용|조선기자재|선박건조|선박엔진|선박블록"),
]
INDUSTRIES = [
    ("반도체", "반도체"), ("제약·바이오", "의약|의료용품|생명과학"),
    ("의료기기", "의료용 기기"), ("자동차", "자동차"), ("조선", "선박|보트"),
    ("방산·항공", "항공기|우주선"), ("철강", "철강"), ("비철금속", "비철금속"),
    ("음식료", "식품|음료|식료|육류|수산물|낙농|곡물|동물용 사료|식용|과실|주류"),
    ("패션", "의복|가죽|신발|섬유|원단|직물"), ("건설", "건물 건설|토목|건설업|건설 관련"),
    ("건자재", "시멘트|석회|건축자재"), ("이차전지", "이차전지"),
    ("소프트웨어·IT서비스", "소프트웨어|컴퓨터 프로그래밍|시스템 통합"),
    ("콘텐츠", "방송프로그램|영화|오디오물|영상물"), ("통신장비", "통신 및 방송"),
    ("전자부품", "전자부품"), ("기계", "기계 제조업"), ("화학", "화학|합성수지"),
    ("물류·운송", "운송업|운송 관련|운송관련|창고업"), ("보험", "보험업"),
    ("은행", "은행|저축기관"), ("증권", "금융 지원 서비스"), ("지주·기타금융", "기타 금융"),
    ("전기장비", "전동기|전기장비|전기 변환"), ("유통", "소매업|도매업"),
]


def sector(c):
    if c["ticker"] in BY_CODE:
        return BY_CODE[c["ticker"]]
    product = re.sub(r"\s", "", (c.get("products") or "")[:120])
    industry = c.get("sector") or "미분류"
    for label, regexp in PRODUCTS:
        if re.search(regexp, product, re.I):
            return label
    for label, regexp in INDUSTRIES:
        if re.search(regexp, industry):
            return label
    return industry.removesuffix(" 제조업").split(";")[0].strip() or "미분류"


@dataclass(frozen=True)
class High:
    code: str
    name: str
    group: str
    overview: str
    close: int
    change: float
    peak: int
    streak: int
    hits: int
    observed: int
    amount: int
    cap: int
    volume_ratio: float | None
    market: str


def breakout(bars, days):
    # Only complete 61-session windows can be evaluated. None means unknown.
    flags = []
    for i in range(60, len(days)):
        window = days[i - 60:i + 1]
        if not all(d in bars for d in window):
            flags.append(None)
            continue
        price, volume = bars[days[i]]
        flags.append(volume > 0 and price > max(bars[d][0] for d in window[:-1]))
    return flags


def scan(companies, charts, days, quotes):
    if len(days) < 66 or days != sorted(set(days)):
        raise ValueError("기준일 및 비교 기간 확인 필요")
    trend = [Counter() for _ in range(6)]
    highs, ineligible = [], 0
    for code, bars in charts.items():
        info = companies[code]
        group = sector(info)
        flags = breakout(bars, days)
        if flags[-1] is None:
            ineligible += 1
        for bucket, hit in zip(trend, flags[-6:]):
            if hit:
                bucket[group] += 1
        if not flags[-1]:
            continue
        streak = 0
        for flag in reversed(flags):
            if not flag:
                break
            streak += 1
        price, volume = bars[days[-1]]
        previous = bars[days[-2]][0]
        volume_sum = sum(bars[d][1] for d in days[-21:-1])
        peak = max(bars[d][0] for d in days[-61:-1])
        q = quotes.get(code, {})
        if q.get("day") != days[-1] or q.get("price") != price:
            q = {}
        product = info.get("products")
        intro = product if product and product.strip() not in {"-", "해당없음"} else info.get("sector")
        highs.append(High(code, info["name"], group, intro or group, price, (price / previous - 1) * 100,
                          peak, streak, sum(bool(f) for f in flags[-20:]),
                          sum(f is not None for f in flags[-20:]), q.get("amount", 0), q.get("cap", 0),
                          volume * 20 / volume_sum if volume_sum else None, info["market"]))
    highs.sort(key=lambda h: (h.streak != 1, -h.amount, -h.change, h.code))
    return highs, trend, ineligible


def rank(counts, name):
    return 1 + sum(v > counts[name] for v in counts.values()) if counts[name] else None


def sector_view(trend, comparison=None):
    """Ties use joint ranks. A leader needs at least two names."""
    today = trend[-1]
    yesterday = trend[-2] if comparison is None else comparison
    total = sum(today.values())
    previous_total = sum(sum(day.values()) for day in trend[:-1])
    rows = []
    for group in set().union(*trend, yesterday):
        n = today[group]
        if group == "미분류":
            continue
        prev = yesterday[group]
        now_rank, prev_rank = rank(today, group), rank(yesterday, group)
        past = sum(day[group] for day in trend[:-1])
        share = n / total * 100 if total else None
        delta = share - past / previous_total * 100 if previous_total and share is not None else None
        leader = n >= 2 and now_rank <= 3
        prior = prev >= 2 and prev_rank <= 3
        signal = ""
        if leader and not prior:
            signal = "진입"
        elif prior and not leader:
            signal = "이탈"
        rows.append(dict(group=group, count=n, prev=prev, rank=now_rank, prev_rank=prev_rank,
                         mean=past / 5, share=share, delta=delta, signal=signal, leader=leader))
    return sorted(rows, key=lambda r: (-r["count"], -r["prev"], r["group"]))


MARKETS = {"KOSPI": "코스피", "KOSDAQ": "코스닥"}


def pick(highs):
    """Rank inside each market. Never replace an unfilled slot from another market."""
    def order(h):
        return -h.amount, -h.change, h.code

    return [h for market in MARKETS
            for h in sorted((h for h in highs if h.market == market), key=order)[:5]]


def previous_week(companies, charts, days):
    """Last KRX close of the previous calendar week, also across year boundaries."""
    end = date.fromisoformat(days[-1])
    monday = end - timedelta(days=end.weekday())
    dates = [d for d in days if monday - timedelta(days=7) <= date.fromisoformat(d) < monday]
    if not dates:
        return None
    last = dates[-1]
    i = days.index(last)
    if i < 60:
        return None
    counts = Counter(sector(companies[k]) for k, bars in charts.items()
                     if breakout(bars, days[i - 60:i + 1])[0])
    return last, counts
