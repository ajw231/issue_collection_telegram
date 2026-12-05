from __future__ import annotations

import argparse
from datetime import datetime, timedelta
import html
import json
import os
from pathlib import Path
import subprocess
import sys
import time

from .core import KST, choose_candidates, digest, diversify_issues, render_messages, validate_issues, window_for
from .services import DeliveryUncertain, Gemini, Http, ServiceError, Telegram, collect, collect_corroboration, enrich

ROOT = Path(__file__).resolve().parent.parent


def read_json(path, default=None):
    if not path.exists() and default is not None:
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


class Journal:
    def __init__(self, path, persist=False):
        self.path = path
        self.persist = persist
        self.data = read_json(path, {"schema": 1, "deliveries": {}, "articles": {}})
        if self.data.get("schema") != 1:
            raise ServiceError("발송 이력 형식 오류")

    def save(self):
        write_json(self.path, self.data)
        if self.persist:
            relative = self.path.relative_to(ROOT).as_posix()
            for command in (["git", "add", "--", relative],
                            ["git", "-c", "user.name=issue-briefing-bot", "-c", "user.email=issue-briefing-bot@users.noreply.github.com",
                             "commit", "-m", "chore: save delivery checkpoint [skip ci]", "--", relative],
                            ["git", "push", "origin", "HEAD"]):
                result = subprocess.run(command, cwd=ROOT, capture_output=True)
                if result.returncode:
                    raise ServiceError("발송 이력 저장 실패: 저장소 Actions 쓰기 권한을 확인하세요. 자동 전송을 중단합니다")

    def completed(self, key):
        return self.data["deliveries"].get(key, {}).get("status") == "complete"

    def prepare(self, key, messages):
        hashes = [digest(text) for text in messages]
        record = self.data["deliveries"].get(key)
        if record:
            if record["hashes"] != hashes:
                raise ServiceError("이 날짜의 부분 발송 내용과 새 결과가 달라 자동 재전송을 중단했습니다. 발송 이력을 확인하세요")
            if any(status == "pending" for status in record["parts"]):
                raise ServiceError("이전 전송의 성공 여부가 불명확합니다. 텔레그램 수신 여부 확인 전에는 재전송하지 않습니다")
        else:
            record = {"status": "in_progress", "hashes": hashes, "parts": ["ready"] * len(messages)}
            self.data["deliveries"][key] = record
            self.save()
        return record


def send_once(journal, key, messages, telegram, chat, article_ids, day, failed_sectors=()):
    if journal.completed(key):
        return 0
    record = journal.prepare(key, messages)
    delivered = 0
    for index, message in enumerate(messages):
        if record["parts"][index] == "sent":
            continue
        # Persist before the network call. An ambiguous timeout is never blindly retried.
        record["parts"][index] = "pending"
        journal.save()
        try:
            telegram.send(chat, message)
        except DeliveryUncertain:
            raise
        except ServiceError:
            record["parts"][index] = "ready"
            journal.save()
            raise
        record["parts"][index] = "sent"
        journal.save()
        delivered += 1
        time.sleep(1.1)
    record["status"] = "complete"
    record["failed_sectors"] = list(failed_sectors)
    journal.data["articles"].update({article_id: day for article_id in article_ids})
    threshold = (datetime.fromisoformat(day) - timedelta(days=14)).date().isoformat()
    journal.data["articles"] = {k: v for k, v in journal.data["articles"].items() if v >= threshold}
    journal.data["deliveries"] = {k: v for k, v in journal.data["deliveries"].items() if k[:10] >= threshold}
    journal.save()
    return delivered


def require_chat():
    chat = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not chat or not chat.lstrip("-").isdigit():
        raise ServiceError("TELEGRAM_CHAT_ID Secret이 없습니다. 먼저 pair 모드로 대화방 번호를 확인하세요")
    return chat


def build(config, sources, now, http, journal):
    start, end = window_for(now, config["window"], config["cutoff_hour"])
    print("뉴스 목록 수집 중...", flush=True)
    pool, coverage = collect(sources, config, start, end, http)
    selected = {}
    for sector in config["sectors"]:
        for article in choose_candidates(pool, sector, config["max_candidates_per_sector"]):
            selected[article.url] = article
    print(f"기간 내 후보 {len(pool)}건, 본문 확인 대상 {len(selected)}건", flush=True)
    articles = enrich(list(selected.values()), sources, config, http)
    # Keep today's partially sent plan stable; only suppress completed earlier windows.
    day = end.date().isoformat()
    articles = [a for a in articles if journal.data["articles"].get(a.id, day) >= day]
    report = {"date": day, "window": config["window"], "start": start.isoformat(), "end": end.isoformat(),
              "window_label": f"{start:%m/%d %H:%M} ~ {end:%m/%d %H:%M} KST (종료 시각 미포함)",
              "coverage": coverage, "issues": [], "sector_errors": {}, "rejected": 0,
              "input_source_stats": {}, "crosschecks": {}, "quality_warnings": {}}
    if not any(row["status"] != "failed" for row in coverage):
        raise ServiceError("모든 정보원 수집 실패. 정상 브리핑을 만들지 않았습니다")
    model = Gemini(http, config)
    print("Gemini 모델: " + model.model, flush=True)
    used_ids = set()
    for sector in config["sectors"]:
        chosen = choose_candidates(articles, sector, config["max_candidates_per_sector"])
        counts = {}
        for a in chosen:
            row = counts.setdefault(a.source_name, {'region': a.region, 'candidates': 0, 'body': 0, 'feed_excerpt': 0, 'headline': 0, 'preview': 0})
            row['candidates'] += 1
            row[a.evidence_scope] = row.get(a.evidence_scope, 0) + 1
        report['input_source_stats'][sector] = counts
        print(config['sectors'][sector]['name'] + ' 입력 출처: ' + ', '.join(f'{name} {row["candidates"]}건' for name, row in counts.items()), flush=True)
        if not chosen:
            relevant_sources = {s["id"] for s in sources if sector in s["sectors"] and not s.get("supplemental")}
            if not any(row["id"] in relevant_sources and row["status"] != "failed" for row in coverage):
                report["sector_errors"][sector] = "기본 정보원 수집 실패"
            continue
        try:
            print(config["sectors"][sector]["name"] + " 요약·근거 검수 중...", flush=True)
            raw = model.summarize(chosen, sector, config)
            issues, rejected = validate_issues(raw, chosen, sector, config)
            report["rejected"] += rejected
            counterparts, checks = collect_corroboration(issues, pool, sources, config, sector, start, end, http)
            existing_urls = {a.url for a in chosen}
            extra = [a for a in counterparts if a.url not in existing_urls]
            extra = enrich(extra, sources, config, http) if extra else []
            review_articles = list({a.url: a for a in [*chosen, *extra]}.values())
            report['crosschecks'][sector] = checks
            print(f"추가 대조 후보 {len(extra)}건, 검색 실행 {sum(x['status'] != 'pool_only' for x in checks)}회", flush=True)
            audited = model.audit(issues, review_articles, sector, config)
            report["rejected"] += max(0, len(issues) - len(audited))
            audited = diversify_issues(audited, config['max_issues_per_sector'])
            for issue in audited:
                if set(issue["article_ids"]) & used_ids:
                    continue
                used_ids.update(issue["article_ids"])
                report["issues"].append(issue)
            selected_issues = [i for i in report['issues'] if i['sector'] == sector]
            names = {s['name'] for i in selected_issues for s in i['sources']}
            regions = {s.get('region') for i in selected_issues for s in i['sources']}
            warnings = []
            if len(names) == 1 and len(selected_issues) >= 2:
                warnings.append('선정 기사 출처가 ' + next(iter(names)) + ' 1곳에 집중됐습니다.')
            if selected_issues and not any(i['label'] in ('복수 출처 대조·자동', '공식 원문 대조·자동') for i in selected_issues):
                warnings.append('이번 선정 결과에 복수·공식 출처 대조를 통과한 이슈가 없습니다.')
            if selected_issues and '해외' not in regions and any(a.region == '해외' for a in chosen):
                warnings.append('해외 후보는 검토했으나 이번 선정 결과에는 포함되지 않았습니다.')
            report['quality_warnings'][sector] = warnings
        except (ServiceError, ValueError) as error:
            report["sector_errors"][sector] = str(error)
            print(config["sectors"][sector]["name"] + " 요약·검수 실패: " + str(error), flush=True)
    report["model_calls"] = model.calls
    report["model_attempts"] = model.attempts
    report["model_retries"] = model.retries
    report["usage"] = model.usage
    report["candidate_count"] = len(articles)
    return report


def export_report(report, messages):
    output = ROOT / "output"
    write_json(output / "report.json", report)
    text = "\n\n────────\n\n".join(messages)
    (output / "telegram-preview.html").write_text(
        '<!doctype html><html lang="ko"><meta charset="utf-8"><title>브리핑 미리보기</title>'
        '<style>body{max-width:800px;margin:40px auto;padding:20px;font:16px/1.7 system-ui;white-space:pre-wrap}a{color:#175cd3}</style><body>' + text + "</body></html>", encoding="utf-8")
    (output / "telegram-preview.txt").write_text(text, encoding="utf-8")


def main(argv=None):
    parser = argparse.ArgumentParser(description="AI·소비재 뉴스 브리핑")
    parser.add_argument("mode", choices=["pair", "check", "sources", "preview", "send", "scheduled", "retry_ai", "retry_consumer"])
    parser.add_argument("--state", default=".state/sent.json")
    args = parser.parse_args(argv)
    print("실행 버전: telegram-quality-v4", flush=True)
    config = read_json(ROOT / "config.json")
    sources = read_json(ROOT / "sources.json")
    repair_sector = {'retry_ai': 'ai', 'retry_consumer': 'consumer'}.get(args.mode)
    if repair_sector:
        config['sectors'] = {repair_sector: config['sectors'][repair_sector]}
        sources = [s for s in sources if repair_sector in s['sectors']]
    http = Http(config["request_timeout_seconds"])
    if args.mode == "pair":
        Telegram(http).pair(os.getenv("PAIR_CODE", "").strip())
        print("대화방 번호 안내를 해당 텔레그램 개인 대화방에 보냈습니다. 로그에는 번호를 표시하지 않습니다.")
        return 0
    if args.mode == "check":
        telegram = Telegram(http)
        telegram.call("getMe", {})
        chat = require_chat()
        telegram.call("getChat", {"chat_id": chat})
        result = Gemini(http, config).ask('Return only {"ok":true}.')
        if result.get("ok") is not True:
            raise ServiceError("Gemini 시험 응답 검증 실패")
        telegram.send(chat, "✅ 텔레그램·Gemini 연결 확인 완료. 아직 정기 브리핑 활성화 여부는 GitHub의 ENABLE_DAILY 설정을 확인해야 합니다.")
        print("연결 시험 통과. 계정의 무료 요금제 여부는 AI Studio에서 별도로 확인해야 합니다.")
        return 0
    now = datetime.now(KST)
    start, end = window_for(now, config["window"], config["cutoff_hour"])
    if args.mode == "sources":
        articles, coverage = collect(sources, config, start, end, http)
        write_json(ROOT / "output" / "source-health.json", {"window_start": start.isoformat(), "window_end": end.isoformat(), "sources": coverage, "candidates": len(articles)})
        for item in coverage:
            print(f"{item['name']}: {item['status']}, 기간 내 후보 {item['usable']}건")
        return 0 if any(x["status"] != "failed" for x in coverage) else 1
    sending = args.mode in ("send", "scheduled", "retry_ai", "retry_consumer")
    chat = require_chat() if sending else None
    telegram = Telegram(http) if sending else None
    if sending:
        telegram.call("getChat", {"chat_id": chat})
    state_path = (ROOT / args.state).resolve()
    if not state_path.is_relative_to(ROOT):
        raise ServiceError("발송 이력 경로는 프로젝트 안에 있어야 합니다")
    persist = sending and os.getenv("STATE_COMMIT_ENABLED") == "true"
    journal = Journal(state_path, persist)
    base_key = end.date().isoformat() + ":" + config["window"]
    key = base_key + ':repair:' + repair_sector if repair_sector else base_key
    base_record = journal.data['deliveries'].get(base_key, {})
    if repair_sector and base_record.get('status') == 'complete' and 'failed_sectors' in base_record and repair_sector not in base_record['failed_sectors']:
        print('이 분야는 이미 정상 발송됐습니다. 중복 보충하지 않습니다.')
        return 0
    if sending and journal.completed(key):
        failed = journal.data['deliveries'][key].get('failed_sectors', [])
        if failed:
            print('이 기간은 부분 발송됐습니다. 미완료 분야: ' + ', '.join(failed) + '. retry_ai 또는 retry_consumer로 보충하세요.')
        else:
            print("이 집계 기간의 브리핑은 이미 발송 완료했습니다. 재발송하지 않습니다.")
        return 1 if failed else 0
    report = build(config, sources, now, http, journal)
    report['supplemental'] = bool(repair_sector)
    report['status'] = 'failed' if len(report['sector_errors']) == len(config['sectors']) else ('partial' if report['sector_errors'] else 'complete')
    messages = render_messages(report, config)
    export_report(report, messages)
    print(f"후보 {report['candidate_count']}건, 선정 {len(report['issues'])}건, "
          f"AI 작업 {report['model_calls']}회, HTTP 요청 {report['model_attempts']}회 "
          f"(재시도 {report['model_retries']}회 포함)", flush=True)
    if args.mode == "preview":
        print("미리보기 완료. 텔레그램으로 전송하지 않았습니다.")
        return 1 if report["sector_errors"] else 0
    if len(report["sector_errors"]) == len(config["sectors"]):
        raise ServiceError("요청한 모든 분야의 요약에 실패해 브리핑 전송을 중단했습니다. output/report.json 확인")
    if args.mode == "scheduled":
        target = now.replace(hour=config["delivery_hour"], minute=config["delivery_minute"], second=0, microsecond=0)
        delay = (target - datetime.now(KST)).total_seconds()
        if delay > 3600:
            raise ServiceError("발송 시각까지 1시간 이상 남았습니다. 예약 실행 시각을 확인하세요")
        while delay > 0:
            time.sleep(min(delay, 20))
            delay = (target - datetime.now(KST)).total_seconds()
    count = send_once(journal, key, messages, telegram, chat,
                      {i for issue in report["issues"] for i in issue["article_ids"]}, report["date"], report['sector_errors'])
    if repair_sector and not report['sector_errors'] and repair_sector in base_record.get('failed_sectors', []):
        base_record['failed_sectors'].remove(repair_sector)
        journal.save()
    print(f"텔레그램 메시지 {count}개 발송 완료")
    if report['sector_errors']:
        print('부분 발송 완료 — 미완료 분야: ' + ', '.join(report['sector_errors']) + '. 이 때문에 실행은 실패로 표시됩니다.', flush=True)
    return 1 if report["sector_errors"] else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ServiceError, ValueError) as error:
        print("오류: " + str(error), file=sys.stderr)
        sys.exit(1)
    except Exception as error:
        # No raw traceback containing request URLs, headers or credentials.
        print("오류: 처리되지 않은 " + type(error).__name__ + ". 비밀키를 포함한 상세 요청은 출력하지 않습니다.", file=sys.stderr)
        sys.exit(1)
