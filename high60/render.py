"""Plain Telegram HTML, split only between companies."""
import html
from .evidence import clean
from .screen import sector_view

esc = html.escape


def amount(won):
    if not won:
        return "미확인"
    if won >= 10**12:
        return f"{won / 10**12:,.2f}조"
    if won >= 10**8:
        return f"{won / 10**8:,.0f}억"
    return f"{won / 10**4:,.0f}만"


def summary(day, highs, trend, coverage):
    n = len(highs)
    first = sum(h.streak == 1 for h in highs)
    prev = sum(trend[-2].values())
    lines = [f"<b>📈 [{day}] 60일 신고가 · 종가 기준</b>",
             f"총 <b>{n}종목</b> (전일 {n - prev:+}개)  |  신규 {first} · 연속 {n - first}"]
    rows = sector_view(trend)
    leaders = [row for row in rows if row["leader"]]
    old = sorted(r["group"] for r in rows if r["prev_rank"] == 1 and r["prev"] >= 2)
    new = sorted(r["group"] for r in leaders if r["rank"] == 1)
    if old and new and old != new:
        def short(groups):
            return esc("·".join(groups[:3])) + (f" 외 {len(groups)-3}" if len(groups) > 3 else "")
        lines.append(f"🔄 1위 변화  {short(old)} → {short(new)}")
    if leaders:
        lines += ["", "<b>🔥 주도 업종</b>  전일 → 오늘 · 직전 5일 평균"]
        for r in leaders[:6]:
            tag = "  ↑" if (r["delta"] or 0) >= 2 and r["count"] - r["mean"] >= 2 else ""
            change = f' ({r["delta"]:+.1f}%p)' if r["delta"] is not None else ""
            names = [h.name for h in sorted(highs, key=lambda h: (-h.amount, -h.change))
                     if h.group == r["group"]][:2]
            lines += [f'<b>{r["rank"]}위 {esc(r["group"])}</b>  {r["prev"]} → {r["count"]}개 · 평균 {r["mean"]:.1f}개{tag}',
                      f'   비중 {r["share"]:.1f}%{change}  |  {esc(" · ".join(names))}']
        if len(leaders) > 6:
            lines.append(f"공동 순위 {len(leaders) - 6}개 업종 더 있음")
    elif n:
        lines += ["", "같은 업종에서 2개 이상 돌파한 상위 업종 없음"]
    else:
        lines += ["", "오늘은 직전 60거래일 최고 종가를 넘은 종목이 없습니다."]
    emerged = [r for r in rows if r["signal"] == "진입"]
    faded = [r for r in rows if r["signal"] == "이탈"]
    if emerged or faded:
        lines.append("")
        for group, tag in [(emerged, "🆕 상위권 진입"), (faded, "↘ 상위권 이탈")]:
            if group:
                label = " · ".join(f'{r["group"]} {r["prev"]}→{r["count"]}' for r in group[:5])
                lines.append(tag + "  " + esc(label) + (f" 외 {len(group)-5}개" if len(group)>5 else ""))
    # Ignore broad market rallies where the sector's share does not expand.
    rising = [r for r in rows if r["count"] - r["mean"] >= 2 and
              r["delta"] is not None and r["delta"] >= 2 and not r["leader"]]
    if rising:
        lines += ["", "📍 상위권 밖 확산  " + " · ".join(
            f'{esc(r["group"])} {r["mean"]:.1f}→{r["count"]}개' for r in rising[:3])]
    lines += ["", "상위권은 2종목 이상 공동 3위까지 · ↑ 평균 대비 2종목·2%p 이상 확대",
              "비중은 전체 신고가 대비, 증감은 직전 5일 합산 비중 대비",
              esc(coverage)]
    return "\n".join(lines)


def detail(i, h, evidence, analysis):
    items, failures = evidence
    streak = "🆕 신규" if h.streak == 1 else f"🔥 {h.streak}일 연속"
    name = esc(h.name)
    chart = f"https://m.stock.naver.com/domestic/stock/{h.code}/chart"
    mult = f" · 거래량 {h.volume_ratio:.1f}배" if h.volume_ratio is not None else ""
    lines = [f'<b>{i:02d}. <a href="{chart}">{name}</a></b>  {streak} | {esc(h.group)}',
             f'시총 {amount(h.cap)} · <b>{h.close:,}원</b> ({h.change:+.1f}%)',
             f'거래대금 {amount(h.amount)}{mult}',
             f'직전 고점 {h.peak:,}원 · 최근 {h.observed}일 중 신고가 {h.hits}회',
             f'🏢 {esc(clean(h.overview, 72))}']
    if analysis:
        index, logic, watch = analysis
        source = items[index]
    else:
        source = items[0] if items and items[0]["event"] else None
    if source:
        title = esc(clean(source["title"], 69))
        label = esc(source["label"])
        lines.append(f'🔎 <a href="{source["url"]}">{label} {source["day"]}</a> · {title}')
    elif failures == 2:
        lines.append("🔎 뉴스·공시 수집 실패")
    else:
        lines.append("🔎 뚜렷한 개별 재료 미확인" + (" (일부 출처 누락)" if failures else ""))
    if analysis:
        lines.extend([f"💡 투자 가설 · {esc(logic)}", f"📌 확인 · {esc(watch)}"])
    else:
        lines.append("💡 투자 가설 보류 · 직전 고점 위에서 종가 유지 여부 확인")
    return "\n".join(lines)


def chunks(cards):
    buf, keys = [], []
    for key, body in cards:
        if len(body) > 3500:
            raise ValueError("single message too long")
        if buf and (len(buf) == 6 or len("\n\n".join(buf + [body])) > 3500):
            yield keys, "\n\n".join(buf)
            buf, keys = [], []
        keys.append(key)
        buf.append(body)
    if buf:
        yield keys, "\n\n".join(buf)
