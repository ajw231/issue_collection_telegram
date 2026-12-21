"""Daily consumer and twice-daily AI and energy briefings."""
import argparse
from datetime import datetime, timedelta
import os
import sys

from .__main__ import ROOT, Journal, build, export_report, read_json, require_chat, send_once, write_json
from .core import KST, digest, window_for
from .coverage import TOPICS, configure
from .edition import deduplicate, render
from .filings import append_filings, collect_filings
from .services import Http, ServiceError, Telegram, collect

VERSION = 'telegram-industry-v7.2.1'
TOKENS = {'ai': 'TELEGRAM_BOT_TOKEN', 'power': 'POWER_BOT_TOKEN', 'consumer': 'CONSUMER_BOT_TOKEN'}
SCHEDULES = {
    '0 23 * * *': (8, ('ai', 'power')),
    '0 10 * * *': (19, ('consumer',)),
    '0 11 * * *': (20, ('ai', 'power')),
}


def run_plan(mode, topic, now):
    if mode != 'scheduled':
        return (tuple(TOPICS) if topic == 'all' else (topic,)), now
    cron = os.getenv('BRIEFING_CRON', '')
    if cron not in SCHEDULES:
        raise ServiceError('등록된 정기 실행 시간이 아닙니다')
    hour, topics = SCHEDULES[cron]
    created = os.environ.get('BRIEFING_CREATED_AT')
    anchor = datetime.fromisoformat(created).astimezone(KST) if created else now.astimezone(KST)
    end = anchor.replace(hour=hour, minute=0, second=0, microsecond=0)
    if end > anchor:
        end -= timedelta(days=1)
    return topics, end


def settings(topic):
    config, sources = configure(read_json(ROOT / 'config.json'), read_json(ROOT / 'sources.json'), topic)
    daily = topic == 'consumer'
    config.update(topic=topic, scenario_mode=True, min_importance=3, screening_mode='contextual',
                  window='rolling_0700' if daily else 'twice_daily', cutoff_hour=19 if daily else 8,
                  delivery_hours=[19] if daily else [8, 20], max_model_calls=2, audit_recovery_groups=1)
    config.pop('max_issues_per_sector', None)
    config.pop('target_min_issues_per_sector', None)
    return config, sources


def client(http, topic):
    name = TOKENS[topic]
    token = os.getenv(name, '').strip()
    if token and any(token == os.getenv(key, '').strip() for key in TOKENS.values() if key != name):
        raise ServiceError('중복된 봇 토큰입니다. 봇별 Secret을 확인하세요')
    return Telegram(http, name)


def supplemental(journal, config, sources, target=None):
    pending = [(k, v) for k, v in journal.data['deliveries'].items()
               if (target is None or k == target) and ':repair:' not in k
               and v.get('status') == 'complete' and v.get('failed_sectors')]
    if not pending:
        return None
    key, record = max(pending, key=lambda item: item[0])
    failed = set(record['failed_sectors'])
    if not failed.issubset(config['sectors']):
        raise ServiceError('이전 실패 부문과 현재 설정이 다릅니다')
    config['sectors'] = {s: d for s, d in config['sectors'].items() if s in failed}
    config['exclude_same_window'] = True
    narrowed = [dict(src, sectors=[s for s in src['sectors'] if s in failed])
                for src in sources if failed.intersection(src['sectors'])]
    return key, datetime.fromisoformat(key.split('|')[0]), narrowed


def run_topic(mode, topic, now, http, seen, root):
    cfg, sources = settings(topic)
    output = root / 'output' / topic
    if mode in ('pair', 'check'):
        bot = client(http, topic)
        if mode == 'pair':
            bot.pair(os.getenv('PAIR_CODE', '').strip())
        else:
            identity = bot.call('getMe', {})
            chat = require_chat()
            target = bot.call('getChat', {'chat_id': chat})
            if not isinstance(identity, dict) or not identity.get('is_bot') or not isinstance(target, dict) or str(target.get('id')) != chat:
                raise ServiceError('봇 또는 대화방 확인 실패')
            print(f"{topic} · 봇 인증 및 대화방 조회 성공")
        return 0
    sending = mode in ('scheduled', 'send', 'retry_failed')
    journal = Journal(root / '.state' / ('briefing-' + topic + '.json'),
                      sending and os.environ.get('STATE_COMMIT_ENABLED') == 'true')
    start, end = window_for(now, cfg['window'], cfg['cutoff_hour'])
    base_key = end.isoformat() + '|' + topic
    repair = mode == 'retry_failed' or (sending and journal.completed(base_key)
                                        and bool(journal.data['deliveries'][base_key].get('failed_sectors')))
    if repair:
        plan = supplemental(journal, cfg, sources, None if mode == 'retry_failed' else base_key)
        if not plan:
            print(topic + ' · 보충할 회차 없음')
            return 0
        base_key, now, sources = plan
        start, end = window_for(now, cfg['window'], cfg['cutoff_hour'])
        seen.update(journal.data['deliveries'][base_key].get('event_ids', []))
    if mode == 'sources':
        pool, coverage = collect(sources, cfg, start, end, http)
        _, filing_status = collect_filings(cfg, start, end, http)
        write_json(output / 'source-health.json', {'window_start': start.isoformat(), 'window_end': end.isoformat(),
                                                 'sources': coverage, 'candidates': len(pool), 'filings': filing_status})
        return int(not any(x['status'] != 'failed' for x in coverage))
    key = base_key
    if repair:
        key += ':repair:' + digest('|'.join(sorted(cfg['sectors'])))
        # A partial supplement may itself have delivered some verified stories.
        # Keep its checkpoint intact; resume only an unfinished attempt.
        prefix = key
        attempt = 1
        while journal.completed(key):
            attempt += 1
            key = prefix + ':' + str(attempt)
    if sending and journal.completed(key):
        previous = journal.data['deliveries'][key]
        seen.update(previous.get('event_ids', []))
        print(f'{topic} · 해당 회차 발송 완료, 재전송 생략')
        return int(bool(previous.get('failed_sectors')))
    if sending:
        bot = client(http, topic)
        chat = require_chat()
        bot.call('getChat', {'chat_id': chat})
    filings, diagnostics = collect_filings(cfg, start, end, http)
    try:
        report = build(cfg, sources, now, http, journal)
    except Exception as error:
        if not filings:
            raise
        # A failed news service must not suppress official notices already verified.
        report = dict(start=start.isoformat(), end=end.isoformat(), issues=[], coverage=[], model_attempts=0,
                      sector_errors={s: '뉴스 처리 중단 · ' + type(error).__name__ for s in cfg['sectors']})
    sent = {aid for aid, stamp in journal.data['articles'].items() if repair or stamp < end.isoformat()}
    append_filings(report, cfg, filings, diagnostics, sent)
    errors = report['sector_errors']
    events = {}
    for item in deduplicate(report['issues']):
        fingerprint = digest(' '.join((item['title'] + ' ' + ' '.join(item['summary'])).casefold().split()))
        if item.get('event_type') == 'filing':
            fingerprint = digest(topic + '|filing|' + item['article_ids'][0])
        if fingerprint not in seen:
            events[fingerprint] = item
    report['issues'] = list(events.values())
    failed = not events and len(errors) == len(cfg['sectors'])
    report.update(topic=topic, version=VERSION, supplemental=repair,
                  status='failed' if failed else ('partial' if errors else 'complete'))
    for sector, progress in report.get('sector_progress', {}).items():
        count = sum(issue['sector'] == sector for issue in events.values())
        progress['duplicates_removed'] += max(0, progress['selected'] - count)
        progress['selected'] = count
    messages = render(report, cfg)
    export_report(report, messages, output)
    print(f"{topic} · 공시 {sum(i['event_type']=='filing' for i in events.values())}건"
          f" · 원제 {sum(i['event_type']=='headline' for i in events.values())}건", flush=True)
    print(f"{topic} · {start:%m/%d %H:%M} → {end:%m/%d %H:%M} · 선정 {len(events)}건 · "
          f"Gemini 요청 {report['model_attempts']}회 · {report['status']}", flush=True)
    for sector, reason in errors.items():
        print(f"  {cfg['sectors'][sector]['name']} · {reason}", flush=True)
    if failed:
        return 1
    if sending:
        articles = {i for issue in events.values() for i in issue['article_ids']}
        count = send_once(journal, key, messages, bot, chat, articles, end.isoformat(), errors,
                          event_ids=list(events), repair_base=base_key if repair else None)
        print(f"{topic} · 텔레그램 발송 성공 {count}개 · 검토 미완료 {len(errors)}개 부문", flush=True)
    seen.update(events)
    return int(bool(errors))


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument('mode', choices=['preview', 'scheduled', 'send', 'retry_failed', 'sources', 'pair', 'check'])
    parser.add_argument('--topic', choices=['all', *TOPICS], default=os.getenv('BRIEFING_TOPIC') or 'all')
    args = parser.parse_args(argv)
    requested = 'ai' if args.mode == 'pair' and args.topic == 'all' else args.topic
    topics, anchor = run_plan(args.mode, requested, datetime.now(KST))
    print(f'{VERSION} · {args.mode} · {", ".join(topics)}', flush=True)
    http = Http(read_json(ROOT / 'config.json')['request_timeout_seconds'], public_cache={})
    seen = set()
    status = 0
    for topic in topics:
        try:
            status |= run_topic(args.mode, topic, anchor, http, seen, ROOT)
        except Exception as exc:
            # A single endpoint must not suppress the other scheduled bot. Do not log credentials.
            reason = str(exc) if isinstance(exc, ServiceError) else type(exc).__name__
            print(f'{topic} · 처리 오류 · {reason}', file=sys.stderr, flush=True)
            status = 1
    return status


if __name__ == '__main__':
    sys.exit(main())
