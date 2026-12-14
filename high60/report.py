"""Run a dry preview or deliver the latest complete KRX session to the dedicated bot."""
import hashlib
import json
import os
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from .evidence import analyze, gather
from .market import baseline, collect, universe
from .render import chunks, detail, summary
from .screen import scan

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
        except (OSError, ValueError, AttributeError):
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


def session_end(now, live):
    today = now.strftime("%Y%m%d")
    if (now.hour, now.minute) < (16, 0):
        if live:
            raise RuntimeError("장중 발송 차단. 16시 이후 실행하세요.")
        return (now - timedelta(days=1)).strftime("%Y%m%d")
    return today


def run(mode):
    now = now_kst()
    live = mode != "preview"
    today = now.strftime("%Y%m%d")
    state = load(today) if live else {}
    if live:
        if state["done"]:
            print("이미 발송 완료")
            return
        if mode == "scheduled" and not os.getenv("HIGH60_BOT_TOKEN", "").strip():
            print("신규 봇 토큰 등록 대기. 기존 이슈 봇으로 보내지 않습니다.")
            return
        if state["pending"]:
            if mode == "scheduled":
                raise RuntimeError("전송 결과 불명확. 텔레그램 확인 후 수동 실행 필요")
            # Explicit manual send retries the unresolved batch, preserving all confirmed receipts.
            state["pending"] = []
        if not re.fullmatch(r"\d+:[a-zA-Z0-9_-]{20,}", os.getenv("HIGH60_BOT_TOKEN", "").strip()):
            raise RuntimeError("HIGH60_BOT_TOKEN 확인 필요")
        if not re.fullmatch(r"[1-9]\d*", os.getenv("TELEGRAM_CHAT_ID", "").strip()):
            raise RuntimeError("기존 개인 대화방 TELEGRAM_CHAT_ID 확인 필요")
    days, seed = baseline(session_end(now, live))
    day = days[-1]
    if live and day != today:
        print("당일 일봉 없음. 휴장 또는 데이터 지연으로 발송 생략")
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
    remaining = [h for h in highs if receipt(day, h.code) not in sent]
    evidence = gather(remaining, day)
    analysis = analyze(remaining, evidence)
    header = summary(day, highs, trend, coverage)
    header += "\n거래량 배수는 직전 20일 평균 대비 · 뉴스와 공시는 장 마감 전 7일 기준"
    if day != today and not live:
        header += "\n과거일 미리보기는 당일 시총·거래대금이 없을 수 있습니다."
    if remaining:
        header += f"\n자료 기반 투자 가설 {len(analysis)}건 · 그 외는 판단 보류"
    cards = [(receipt(day, h.code), detail(i, h, evidence[h.code], analysis.get(h.code)))
             for i, h in enumerate(highs, 1) if receipt(day, h.code) not in sent]
    messages = [(["summary"], header), *chunks(cards)]
    if not live:
        OUT.mkdir(parents=True, exist_ok=True)
        (OUT / "preview.txt").write_text("\n\n──────────\n\n".join(b for _, b in messages), encoding="utf-8")
        return
    if now_kst().strftime("%Y%m%d") != today:
        raise RuntimeError("날짜 변경으로 발송 취소")
    deliver(messages, state)
    print("발송 완료")
