"""Run a dry preview or deliver the latest complete KRX session to the dedicated bot."""
from http.client import HTTPException
import hashlib
import json
import os
import re
import time
from datetime import date, datetime, timedelta, timezone
from collections import Counter
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from .evidence import analyze, gather
from .market import baseline, collect, universe, verify_closes
from .profile import profiles
from .render import detail, summary
from .screen import pick, previous_week, scan

KST = timezone(timedelta(hours=9))
STATE = Path(".state/high60.json")
OUT = Path("output/high60")


def now_kst():
    return datetime.now(KST)


def receipt(day, key):
    # Keep lists of actual tickers and news out of the public repository.
    return hashlib.sha256(f"{day}:{key}".encode()).hexdigest()[:20]


def load(day):
    if STATE.exists():
        saved = json.loads(STATE.read_text("utf-8"))
        if saved.get("day") == day:
            return saved
    return dict(day=day, done=False, sent=[], pending=[])


def persist(state):
    STATE.parent.mkdir(exist_ok=True)
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(STATE)


class Rejected(Exception):
    """A definitive Telegram rejection is safe to retry."""


def send(text):
    token = os.environ["HIGH60_BOT_TOKEN"].strip()
    chat = os.environ["TELEGRAM_CHAT_ID"].strip()
    data = {"chat_id": chat, "text": text, "parse_mode": "HTML",
            "disable_notification": not text.startswith("<b>📈"),
            "link_preview_options": {"is_disabled": True}}
    for attempt in range(3):
        try:
            req = Request("https://api.telegram.org/bot" + token + "/sendMessage",
                          data=json.dumps(data).encode(), headers={"Content-Type": "application/json"})
            with urlopen(req, timeout=25) as r:
                if json.load(r).get("ok") is True:
                    return
            raise Rejected("텔레그램 수신 거절")
        except HTTPError as exc:
            if exc.code == 429 and attempt < 2:
                time.sleep(35)
                continue
            if 400 <= exc.code < 500:
                raise Rejected(f"텔레그램 요청 거절 {exc.code}. 새 봇의 /start 및 토큰 확인") from None
            break
        except (OSError, ValueError, AttributeError, HTTPException):
            break
    raise RuntimeError("전송 결과 불명확. 중복 방지를 위해 자동 재전송 보류") from None


def deliver(messages, state, sender=send, save=persist):
    if state.get("done"):
        return
    if state.get("pending"):
        raise RuntimeError("직전 발송 결과 확인 필요")
    for keys, body in messages:
        if set(state["sent"]).issuperset(keys):
            continue
        if set(state["sent"]).intersection(keys):
            raise RuntimeError("이미 발송된 종목이 포함됨")
        state["pending"] = keys
        save(state)
        try:
            sender(body)
        except Rejected:
            state["pending"] = []
            save(state)
            raise
        state["sent"].extend(keys)
        state["pending"] = []
        save(state)
        time.sleep(1.15)
    state["done"] = True
    save(state)


def friday_window(now):
    return now.weekday() == 4 and now.hour >= 18


def session_end(now, live):
    if live and not friday_window(now):
        raise RuntimeError("발송은 한국시간 금요일 18시 이후에만 가능합니다.")
    if now.hour < 16:
        now = now - timedelta(days=1)
    return now.strftime("%Y%m%d")


def valid_week(day, now):
    gap = (now.date() - date.fromisoformat(day)).days
    return 0 <= gap <= now.weekday()


def run(mode):
    now = now_kst()
    live = mode != "preview"
    if live and not friday_window(now):
        print("한국시간 금요일 18시 이후에만 발송합니다.")
        return
    today = now.strftime("%Y%m%d")
    state = load(today) if live else {}
    if live:
        if state["done"]:
            print("이미 발송 완료")
            return
        if state["pending"]:
            if mode == "scheduled":
                raise RuntimeError("전송 결과 불명확. 텔레그램 확인 후 수동 실행 필요")
            state["pending"] = []
        if not re.fullmatch(r"\d+:[a-zA-Z0-9_-]{20,}", os.getenv("HIGH60_BOT_TOKEN", "").strip()):
            raise RuntimeError("HIGH60_BOT_TOKEN 확인 필요")
        if not re.fullmatch(r"[1-9]\d*", os.getenv("TELEGRAM_CHAT_ID", "").strip()):
            raise RuntimeError("기존 개인 대화방 TELEGRAM_CHAT_ID 확인 필요")
    days, seed = baseline(session_end(now, live))
    day = days[-1]
    if live and not valid_week(day, now):
        print("이번 주 거래일 없음. 지난주 결과를 다시 보내지 않습니다.")
        return
    companies, src = universe()
    bars, quotes, errors = collect(companies, days, seed, live)
    highs, trend, missing = scan(companies, bars, days, quotes)
    screened = len(bars) - missing
    if screened < 0.95 * len(bars):
        raise RuntimeError("60거래일 이력 부족 종목 과다. 발송 보류")
    coverage = f"{src} · {screened:,}종목 비교 · 시세 누락 {errors} · 이력 부족 {missing}"
    print(day, coverage, "신고가", len(highs))
    sent = set(state.get("sent", []))
    if live and any(h.amount <= 0 for h in highs):
        raise RuntimeError("신고가 종목의 거래대금이 누락되어 순위 재확인 필요")
    chosen = pick(highs)
    if live:
        # Pin selection to the first attempt to prevent delayed quotes from
        # changing the top five or creating extra cards after a partial failure.
        by_key = {receipt(day, h.code): h for h in highs}
        if state.get("sent") and "selected" in state:
            if any(k not in by_key for k in state["selected"]):
                raise RuntimeError("재시도 시 원래 선정 종목을 검증하지 못했습니다.")
            chosen = [by_key[k] for k in state["selected"]]
        else:
            state["selected"] = [receipt(day, h.code) for h in chosen]
    if live and any(h.cap <= 0 for h in chosen):
        raise RuntimeError("선정 종목의 시가총액 누락. 재수집 필요")
    remaining = [h for h in chosen if receipt(day, h.code) not in sent]
    if live and remaining:
        verify_closes(remaining, day)
    firm_data = profiles(remaining, companies, day)
    evidence = gather(remaining, day)
    analysis = analyze(remaining, evidence, firm_data)
    print("상세 종목", len(remaining), "스냅샷", sum(bool(p.url) for p in firm_data.values()),
          "관련 자료", sum(bool(rows) for rows, _ in evidence.values()),
          "AI 가설", sum(bool(a.logic) for a in analysis.values()))
    header = summary(day, highs, trend, coverage, previous_week(companies, bars, days))
    header += "\n거래대금·거래량은 시간외 포함 수집 시점 누적치"
    header += "\n거래량은 직전 20거래일 평균 대비 · 이슈는 정규장 마감까지 7일 기준"
    if day != today:
        header += "\n마지막 거래일 종가를 사용했습니다."
    if not live and day != today:
        header += "\n과거일 미리보기는 시총·거래대금과 순위가 달라질 수 있습니다."
    messages = [(["summary"], header)]
    ranks = Counter()
    for h in chosen:
        ranks[h.market] += 1
        key = receipt(day, h.code)
        if key in sent:
            continue
        card = detail(ranks[h.market], h, evidence[h.code], analysis.get(h.code), day, firm_data[h.code])
        messages.append(([key], card))
    if any(len(text.encode("utf-16-le")) // 2 > 4000 for _, text in messages):
        raise RuntimeError("텔레그램 발송 길이 초과")
    if not live:
        OUT.mkdir(parents=True, exist_ok=True)
        (OUT / "preview.txt").write_text("\n\n".join(b for _, b in messages), encoding="utf-8")
        return
    if now_kst().strftime("%Y%m%d") != today:
        raise RuntimeError("날짜 변경으로 발송 취소")
    deliver(messages, state)
    print("발송 완료")
