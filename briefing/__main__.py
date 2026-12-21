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

from .core import KST, choose_candidates, choose_review_candidates, digest, diversify_issues, render_messages, validate_issues, window_for
from .pipeline import build_groups
from .services import DeliveryUncertain, Gemini, Http, ServiceError, Telegram, collect, collect_corroboration, enrich

ROOT = Path(__file__).resolve().parent.parent
VERSION = "telegram-industry-v6.4"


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
        if not self.persist:
            return
        relative = self.path.relative_to(ROOT).as_posix()
        author = ("-c", "user.name=issue-briefing-bot",
                  "-c", "user.email=issue-briefing-bot@users.noreply.github.com")

        def git(stage, *args, allow_failure=False):
            # Never log stderr or remote URLs, which may contain credentials.
            try:
                result = subprocess.run(["git", *args], cwd=ROOT, capture_output=True, timeout=90,
                                        env=dict(os.environ, LC_ALL="C", GIT_TERMINAL_PROMPT="0"))
            except (OSError, subprocess.TimeoutExpired):
                raise ServiceError(f"발송 이력 저장 실패 · {stage} 실행 불가 또는 시간 초과") from None
            if result.returncode and not allow_failure:
                raise ServiceError(f"발송 이력 저장 실패 · {stage}")
            return result

        ref = git("현재 브랜치 확인", "symbolic-ref", "--quiet", "HEAD").stdout.strip().decode()
        git("파일 추가", "add", "--", relative)
        git("커밋", *author, "commit", "-m", "chore: save delivery checkpoint [skip ci]", "--", relative)
        push = ("push", "--porcelain", "origin", "HEAD:" + ref)
        result = git("원격 저장", *push, allow_failure=True)
        if not result.returncode:
            return
        # Only retry an explicit non-fast-forward rejection, never a transport or permission error.
        if not any(line.startswith(b"!\t") and b"[rejected]" in line
                   and line.endswith((b"(non-fast-forward)", b"(fetch first)"))
                   for line in result.stdout.splitlines()):
            raise ServiceError("발송 이력 원격 저장 실패 · 쓰기 권한과 연결 상태를 확인하세요")
        git("최신 이력 조회", "fetch", "--no-tags", "origin", ref)
        git("원격 브랜치 이력 불일치", "merge-base", "--is-ancestor", "HEAD^", "FETCH_HEAD")
        git("동일 발송 이력 변경 감지", "diff", "--quiet", "HEAD^", "FETCH_HEAD", "--", relative)
        # Replay only this one checkpoint on a descendant of the previous HEAD.
        git("발송 이력 통합", *author, "rebase", "--no-autostash", "--onto", "FETCH_HEAD", "HEAD^")
        git("원격 재저장", *push)

    def completed(self, key):
        return self.data["deliveries"].get(key, {}).get("status") == "complete"

    def prepare(self, key, messages):
        hashes = [digest(text) for text in messages]
        record = self.data["deliveries"].get(key)
        if (record and record.get("status") == "in_progress" and record.get("parts")
                and all(part == "ready" for part in record["parts"]) and record["hashes"] != hashes):
            # An explicitly refused first request left no accepted or ambiguous sends.
            record = None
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


def send_once(journal, key, messages, telegram, chat, article_ids, day, failed_sectors=(),
              *, event_ids=None, repair_base=None):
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
    if event_ids is not None:
        record['event_ids'] = event_ids
    if repair_base:
        base = journal.data['deliveries'][repair_base]
        base['failed_sectors'] = record['failed_sectors']
        base.setdefault('event_ids', []).extend(record.get('event_ids', []))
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
    day = end.date().isoformat()
    stamp = end.isoformat() if config['window'] == 'half_day' or config.get('scenario_mode') else day
    sent = journal.data['articles']
    def eligible(rows):
        return [a for a in rows if a.id not in sent or
                (sent[a.id] >= stamp and not config.get('exclude_same_window'))]

    if config.get('scenario_mode'):
        from .recall import screen, finish_news
        pool = eligible(pool)
        config = dict(config, news_scores=screen(pool, config))
    selected = {}
    primary_sources = {s['id'] for s in sources if not s.get('supplemental')}
    for sector in config["sectors"]:
        for article in choose_review_candidates(pool, sector, config, primary_sources):
            selected[article.url] = article
    print(f"기간 내 후보 {len(pool)}건, 본문 확인 대상 {len(selected)}건", flush=True)
    articles = enrich(list(selected.values()), sources, config, http)
    # Keep today's partially sent plan stable; only suppress completed earlier windows.
    articles = eligible(articles)
    if config.get('scenario_mode'):
        # Resolving the publisher URL and reading the body changes Article.id in place.
        # Let the model see the same IDs as the enriched evidence and the send ledger.
        pool = eligible(pool)
        config['news_scores'] = screen(pool, config)
    report = {"date": day, "window": config["window"], "start": start.isoformat(), "end": end.isoformat(),
              "window_label": f"{start:%m/%d %H:%M} ~ {end:%m/%d %H:%M} KST (종료 시각 미포함)",
              "coverage": coverage, "issues": [], "sector_errors": {}, "rejected": 0,
              "input_source_stats": {}, "crosschecks": {}, "quality_warnings": {}}
    if config['window'] == 'half_day':
        report['edition'] = '오전판' if end.hour == 7 else '저녁판'
    if not pool and not any(row["status"] != "failed" for row in coverage):
        report['sector_errors'] = {s: '모든 정보원 수집 실패' for s in config['sectors']}
        report.update(model_calls=0, model_attempts=0, model_retries=0, model_responses=[], usage=[], candidate_count=0)
        return report
    model = Gemini(http, config)
    print("Gemini 모델: " + model.model, flush=True)
    if config.get('groups'):
        build_groups(config, sources, start, end, http, pool, articles, coverage, report, model)
    else:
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
    report["model_responses"] = model.responses
    report["review_diagnostics"] = model.review_diagnostics
    report["candidate_count"] = len(articles)
    if config.get('scenario_mode'):
        # Cross-checking can also enrich shared candidates outside the initial sample.
        pool = eligible(pool)
        finish_news(report, pool, config, sources, screen(pool, config), start, end)
    return report


def export_report(report, messages, output=None):
    if output is None:
        output = ROOT / "output"
    write_json(output / "report.json", report)
    text = "\n\n────────\n\n".join(messages)
    (output / "telegram-preview.html").write_text(
        '<!doctype html><html lang="ko"><meta charset="utf-8"><title>브리핑 미리보기</title>'
        '<style>body{max-width:800px;margin:40px auto;padding:20px;font:16px/1.7 system-ui;white-space:pre-wrap}a{color:#175cd3}</style><body>' + text + "</body></html>", encoding="utf-8")
    (output / "telegram-preview.txt").write_text(text, encoding="utf-8")


def main(argv=None):
    parser = argparse.ArgumentParser(description="산업별 12시간 뉴스 브리핑")
    parser.add_argument("mode", choices=["pair", "check", "sources", "preview", "send", "scheduled", "retry_failed", "retry_ai", "retry_consumer"])
    parser.add_argument("--state", default=".state/sent.json")
    args = parser.parse_args(argv)
    print("실행 버전: " + VERSION, flush=True)
    config = read_json(ROOT / "config.json")
    sources = read_json(ROOT / "sources.json")
    repair_sector = {'retry_ai': 'ai', 'retry_consumer': 'consumer'}.get(args.mode)
    if repair_sector and config.get('groups'):
        raise ServiceError('새 산업별 구성에서는 retry_failed 모드를 사용하세요')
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
            print(f"{item['name']}: {item['status']}, RSS 후보 {item['usable']}건, 부문 검색 {item.get('sector_discovered', 0)}건")
        return 0 if any(x["status"] != "failed" for x in coverage) else 1
    sending = args.mode in ("send", "scheduled", "retry_failed", "retry_ai", "retry_consumer")
    chat = require_chat() if sending else None
    telegram = Telegram(http) if sending else None
    if sending:
        telegram.call("getChat", {"chat_id": chat})
    state_path = (ROOT / args.state).resolve()
    if not state_path.is_relative_to(ROOT):
        raise ServiceError("발송 이력 경로는 프로젝트 안에 있어야 합니다")
    persist = sending and os.getenv("STATE_COMMIT_ENABLED") == "true"
    journal = Journal(state_path, persist)
    base_key = (end.strftime('%Y-%m-%dT%H:%M') if config['window'] == 'half_day' else end.date().isoformat()) + ':' + config['window']
    repair_sectors = [repair_sector] if repair_sector else []
    if args.mode == 'retry_failed':
        pending = [(k, v) for k, v in journal.data['deliveries'].items()
                   if ':repair:' not in k and k.endswith(':' + config['window'])
                   and v.get('status') == 'complete' and v.get('failed_sectors')]
        if not pending:
            print('보충할 실패 분야가 없습니다. 전체 실패로 발송 전 중단됐다면 send를 실행하세요.')
            return 0
        base_key, old = max(pending, key=lambda kv: kv[0])
        end = datetime.fromisoformat(base_key.rsplit(':' + config['window'], 1)[0]).replace(tzinfo=KST)
        now = end
        repair_sectors = [s for s in old['failed_sectors'] if s in config['sectors']]
        if not repair_sectors:
            raise ServiceError('기존 실패 분야와 현재 구성의 분야가 다릅니다')
        config['sectors'] = {s: config['sectors'][s] for s in repair_sectors}
        config['exclude_same_window'] = True
        sources = [s for s in sources if set(s['sectors']) & set(repair_sectors)]
        repair_sector = digest('|'.join(sorted(repair_sectors)))
    key = base_key + ':repair:' + repair_sector if repair_sector else base_key
    base_record = journal.data['deliveries'].get(base_key, {})
    if args.mode != 'retry_failed' and repair_sector and base_record.get('status') == 'complete' and 'failed_sectors' in base_record and repair_sector not in base_record['failed_sectors']:
        print('이 분야는 이미 정상 발송됐습니다. 중복 보충하지 않습니다.')
        return 0
    if sending and journal.completed(key):
        failed = journal.data['deliveries'][key].get('failed_sectors', [])
        if failed:
            print('이 기간은 부분 발송됐습니다. 미완료 분야: ' + ', '.join(failed) + '. retry_failed 모드로 보충하세요.')
        else:
            print("이 집계 기간의 브리핑은 이미 발송 완료했습니다. 재발송하지 않습니다.")
        return 1 if failed else 0
    report = build(config, sources, now, http, journal)
    report['version'] = VERSION
    report['supplemental'] = bool(repair_sector)
    report['status'] = 'failed' if len(report['sector_errors']) == len(config['sectors']) else ('partial' if report['sector_errors'] else 'complete')
    messages = render_messages(report, config)
    export_report(report, messages)
    print(f"후보 {report['candidate_count']}건, 선정 {len(report['issues'])}건, "
          f"AI 작업 {report['model_calls']}회, HTTP 요청 {report['model_attempts']}회 "
          f"(재시도 {report['model_retries']}회 포함)", flush=True)
    if report.get('repair_results'):
        outcomes = report['repair_results']
        print(f"탈락 초안 재검토: 수정 {sum(x['outcome'] == 'corrected' for x in outcomes)}건, "
              f"제외 {sum(x['outcome'] == 'discarded' for x in outcomes)}건, "
              f"미해결 {sum(x['outcome'] == 'still_invalid' for x in outcomes)}건", flush=True)
    if report['sector_errors']:
        print('부문별 처리 실패 — output/report.json에도 기록했습니다.', flush=True)
        for sector, reason in report['sector_errors'].items():
            name = config['sectors'].get(sector, {}).get('name', sector)
            print(f'  {name} ({sector}): {reason}', flush=True)
            details = sorted({d['stage'] + ': ' + d['reason'] for d in report.get('validation_rejections', [])
                              if d['sector'] == sector})
            for detail in details:
                print('    검증 탈락: ' + detail, flush=True)
    if args.mode == "preview":
        if report['sector_errors']:
            print('미리보기 파일 생성 완료. 위 부문 처리 실패로 종료 코드 1을 반환합니다. 텔레그램 전송 없음.', flush=True)
        else:
            print("미리보기 완료. 텔레그램으로 전송하지 않았습니다.")
        return 1 if report["sector_errors"] else 0
    if len(report["sector_errors"]) == len(config["sectors"]):
        raise ServiceError("요청한 모든 분야의 요약에 실패해 브리핑 전송을 중단했습니다. output/report.json 확인")
    count = send_once(journal, key, messages, telegram, chat,
                      {i for issue in report["issues"] for i in issue["article_ids"]}, (report.get("end", end.isoformat()) if config["window"] == "half_day" else report["date"]), report['sector_errors'])
    if repair_sectors and base_record.get('failed_sectors'):
        succeeded = set(repair_sectors) - set(report['sector_errors'])
        base_record['failed_sectors'] = [s for s in base_record['failed_sectors'] if s not in succeeded]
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
