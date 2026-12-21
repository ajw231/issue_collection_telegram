"""Render one market overview and one self-contained Telegram message per company."""
from collections import Counter
from html import escape as esc
import re

from .evidence import Analysis, clean
from .profile import infer_buyers
from .screen import MARKETS, pick, sector_view

RULE = "━━━━━━━━━━━━━━"


def amount(won):
    if not won:
        return "미확인"
    if won >= 10**12:
        return f"{won / 10**12:,.2f}".rstrip("0").rstrip(".") + "조원"
    if won >= 10**8:
        return f"{won / 10**8:,.0f}억원"
    return f"{won / 10**4:,.0f}만원"


def md(day):
    return day[4:6] + "." + day[6:8]


def summary(day, highs, trend, coverage, previous=None):
    chosen = pick(highs)
    counts = Counter(h.market for h in highs)
    lines = [f"<b>📈 [{day}] 주간 60일 신고가 · 종가 기준</b>",
             f"전체 {len(highs)}종목  |  시장별 거래대금 상위 총 {len(chosen)}종목"]
    for market, label in MARKETS.items():
        names = [esc(h.name) for h in chosen if h.market == market]
        lines.extend(["", f"<b>{label}</b>  {counts[market]}종목 중 {len(names)}개",
                      " · ".join(names) or "해당 종목이 없습니다."])
    comparison = "직전 거래일"
    if previous:
        prior_day, prior = previous
        comparison = "전주 " + md(prior_day)
    else:
        prior = trend[-2]
    # Ranking changes compare week-ending counts. The 5-session reference
    # for the mean and share always excludes the current session.
    rows = sector_view(trend, prior)
    leaders = [r for r in rows if r["leader"]]
    old = sorted(r["group"] for r in rows if r["prev_rank"] == 1 and r["prev"] >= 2)
    new = sorted(r["group"] for r in leaders if r["rank"] == 1)
    lines += ["", RULE, "<b>🔥 주도 업종 변화</b>",
              f"전체 신고가 기준 · {comparison} → {md(day)}"]
    if old and new and old != new:
        def short(groups):
            return esc("·".join(groups[:3])) + (f" 외 {len(groups)-3}" if len(groups) > 3 else "")
        lines.append(f"1위 교체  {short(old)} → {short(new)}")
    for r in leaders[:6]:
        tag = "  🆕 진입" if r["signal"] == "진입" else ""
        delta = f' ({r["delta"]:+.1f}%p)' if r["delta"] is not None else ""
        lines.append(f'<b>{r["rank"]}위 {esc(r["group"])}</b>  {r["prev"]} → {r["count"]}개{tag}')
        lines.append(f'   직전 5일 평균 {r["mean"]:.1f}개 · 비중 {r["share"]:.1f}%{delta}')
    if len(leaders) > 6:
        lines.append(f"공동 순위 {len(leaders) - 6}개 업종 더 있음")
    if not leaders:
        lines.append("신고가 2개 이상인 상위 업종 없음")
    exits = [f'{r["group"]} {r["prev"]}→{r["count"]}개' for r in rows if r["signal"] == "이탈"]
    if exits:
        lines.append("↘ 상위권 이탈  " + esc(" · ".join(exits[:5])))
    rising = [r for r in rows if not r["leader"] and r["count"] - r["mean"] >= 2
              and r["delta"] is not None and r["delta"] >= 2]
    if rising:
        lines.append("📍 상위권 밖 확산  " + " · ".join(
            f'{esc(r["group"])} {r["mean"]:.1f}→{r["count"]}개' for r in rising[:3]))
    lines += ["", "종목 순위는 종가를 검증한 신고가 종목 기준", "업종 상위권은 2종목 이상 공동 3위까지",
              "비중 증감은 직전 5거래일 합산 비중 대비", esc(coverage)]
    return "\n".join(lines)


def fallback(title):
    # Only state the implication of a specific, cited event, with its condition.
    if re.search(r"취소|해지|중단|미확정|연기|부인|정정|부진|감소|하향|예상|루머|추진|설$|가능성", title):
        return "", ""
    cases = [
        (r"공급계약체결|공급 계약 체결|수주 성공|수주 확정", "계약 물량이 납품·검수되면 매출로 이어질 수 있습니다.", "납기와 매출 인식 시점"),
        (r"판매가 인상|판가 인상|가격 인상 단행", "인상한 가격을 유지하고 물량이 줄지 않으면 제품당 이익이 늘 수 있습니다.", "판매단가와 출하량"),
        (r"품목허가 획득|허가 승인|판매 승인", "허가 이후 유통망과 가격 조건을 확보해야 실제 판매로 이어집니다.", "출시 일정과 첫 분기 판매액"),
        (r"증설 완료|양산 개시|양산 돌입", "추가 생산분에 대한 주문이 확보되면 출하량 증가와 고정비 분산을 기대할 수 있습니다.", "가동률과 신규 주문"),
        (r"영업이익.{0,10}(증가|급증)|흑자전환", "이익 개선이 일회성 요인보다 본업의 채산성 개선에서 왔다면 다음 분기에도 이어질 수 있습니다.", "다음 분기 영업이익률"),
    ]
    for pattern, logic, watch in cases:
        if re.search(pattern, title):
            return logic, watch
    return "", ""


def detail(i, h, evidence, analysis, day, profile):
    items, failures = evidence
    a = analysis or Analysis()
    name = esc(clean(h.name, 45))
    streak = "신규 돌파" if h.streak == 1 else f"{h.streak}거래일 연속"
    products = " · ".join(a.products) if a.products else profile.products
    buyers = infer_buyers(products) or profile.buyers
    if a.customers:
        buyer_line = "주요 고객  " + esc(a.customers)
    elif buyers:
        buyer_line = "주요 수요처(추정)  " + esc(buyers)
    else:
        buyer_line = "주요 고객  공개 자료에서 확인되지 않음"
    ratio = f" · 거래량 {h.volume_ratio:.1f}배" if h.volume_ratio is not None else ""
    lines = [f"<b>{name}</b>  ({md(day)} 15:30 기준)",
             f"{MARKETS[h.market]} 신고가 거래대금 {i}위  ·  {h.code}  ·  {streak}",
             RULE, "<b>💵 Price</b>",
             f"• 종가  <b>{h.close:,}원</b> ({h.change:+.2f}%)",
             f"• 시가총액  {amount(h.cap)}",
             f"• 누적 거래대금  {amount(h.amount)}{ratio}",
             f"• 직전 60일 최고 종가  {h.peak:,}원  →  {(h.close / h.peak - 1)*100:+.2f}%",
             RULE, "<b>🏢 기업 개요</b>",
             "• 산업  " + esc(profile.industry),
             "• 주요 제품  " + esc(clean(products, 108)),
             "• " + buyer_line,
             RULE, "<b>📌 주가 상승 논리</b>"]
    source = items[a.source] if a.source is not None else next((s for s in items if s["event"]), None)
    if source:
        ref = f'<a href="{esc(source["url"])}">{esc(source["label"])} {source["day"]}</a>'
        lines.append(f'• 관련 이슈  {esc(clean(source["title"], 85))}  {ref}')
        logic, watch = a.logic, a.watch
        if a.source is None and source.get("filing"):
            logic, watch = fallback(source["title"])
    else:
        reason = "뉴스·공시 수집 실패" if failures == 2 else "최근 7일 내 뚜렷한 개별 재료 미확인"
        lines.append(f"• {reason}")
        logic, watch = "", ""
    if logic:
        lines.append("• 투자 가설  " + esc(logic))
        lines.append("• 확인 지표  " + esc(watch))
    else:
        lines.append(f"• 최근 {h.observed}거래일 중 {h.hits}회 신고가. 개별 상승 원인은 판단 보류")
        lines.append(f"• 확인 지표  직전 고점 {h.peak:,}원 위에서 종가 유지 여부")
    lines += [RULE, "<b>🔗 스냅샷</b>"]
    if profile.url:
        lines.append(f'<a href="{esc(profile.url)}">{name} 기업 스크리너 열기 ↗</a>')
    else:
        lines.append("스크리너에서 해당 종목을 확인하지 못했습니다.")
    links = [f'<a href="https://m.stock.naver.com/domestic/stock/{h.code}/chart">주가 차트</a>']
    if profile.source:
        links.append(f'<a href="{esc(profile.source)}">기업 정보</a>')
    lines.append("  ·  ".join(links))
    return "\n".join(lines)
