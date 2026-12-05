"""Sector-isolated selection with two bounded model passes per broad group."""
from .core import choose_candidates, diversify_issues, validate_issues
from .services import ServiceError, collect_corroboration, enrich


def source_available(sector, sources, coverage):
    core_ids = {s['id'] for s in sources if sector in s['sectors'] and not s.get('supplemental')}
    return any(row['id'] in core_ids and (row['status'] != 'failed' or
               any(q['sector'] == sector and q['status'] == 'ok' for q in row.get('sector_searches', []))) for row in coverage)


def build_groups(config, sources, start, end, http, pool, articles, coverage, report, model):
    chosen = {}
    primary_sources = {s['id'] for s in sources if not s.get('supplemental')}
    for sector, details in config['sectors'].items():
        chosen[sector] = choose_candidates(articles, sector, config['max_candidates_per_sector'], primary_sources)
        counts = {}
        for a in chosen[sector]:
            row = counts.setdefault(a.source_name, {'region': a.region, 'candidates': 0})
            row['candidates'] += 1
            row[a.evidence_scope] = row.get(a.evidence_scope, 0) + 1
        report['input_source_stats'][sector] = counts
        print(details['name'] + ' 입력: ' + (', '.join(f'{k} {v["candidates"]}건' for k, v in counts.items()) or '후보 없음'), flush=True)
        if not chosen[sector] and not source_available(sector, sources, coverage):
            report['sector_errors'][sector] = '기본 정보원 수집 실패'

    used_ids = set()
    for group, group_details in config['groups'].items():
        sectors = [s for s, details in config['sectors'].items() if details['group'] == group and chosen[s]]
        if not sectors:
            continue
        selected = list({a.id: a for s in sectors for a in chosen[s]}.values())
        maximum = min(group_details['max_issues'], len(sectors) * config['max_issues_per_sector'])
        try:
            print(group_details['name'] + ' 부문별 선정·요약 중...', flush=True)
            raw = model.group_request(selected, sectors, config, maximum)
            drafts = []
            for sector in sectors:
                rows = [i for i in raw['issues'] if i['sector'] == sector]
                accepted, rejected = validate_issues({'issues': rows}, selected, sector, config)
                report['rejected'] += rejected
                if rows and not accepted and rejected:
                    report['sector_errors'][sector] = '선정된 이슈의 근거 검증 실패'
                drafts.extend(accepted)
            # Enforce the total cap even if a provider ignores it. No quota is filled.
            drafts = diversify_issues(drafts, maximum)
            if not drafts:
                continue
            review = {a.url: a for a in selected}
            for sector in sectors:
                items = [i for i in drafts if i['sector'] == sector]
                counterparts, checks = collect_corroboration(items, pool, sources, config, sector, start, end, http)
                extra = [a for a in counterparts if a.url not in review]
                extra = enrich(extra, sources, config, http) if extra else []
                for a in extra:
                    review.setdefault(a.url, a)
                report['crosschecks'][sector] = checks
            print(group_details['name'] + ' 출처 대조·2차 검수 중...', flush=True)
            audited_raw = model.group_request(list(review.values()), sectors, config, maximum, drafts=drafts)
            audited = []
            for sector in sectors:
                rows = [i for i in audited_raw['issues'] if i['sector'] == sector]
                accepted, rejected = validate_issues({'issues': rows}, list(review.values()), sector, config)
                report['rejected'] += rejected
                anchors = {a for i in drafts if i['sector'] == sector for a in i['article_ids']}
                anchored = [i for i in accepted if set(i['article_ids']) & anchors]
                report['rejected'] += len(accepted) - len(anchored)
                if rows and not anchored:
                    report['sector_errors'][sector] = '검수 결과의 근거 또는 기존 이슈 연결 확인 실패'
                audited.extend(anchored)
            for issue in diversify_issues(audited, maximum):
                if set(issue['article_ids']) & used_ids:
                    continue
                used_ids.update(issue['article_ids'])
                report['issues'].append(issue)
                report['sector_errors'].pop(issue['sector'], None)
        except (ServiceError, ValueError) as error:
            for sector in sectors:
                report['sector_errors'][sector] = str(error)
            print(group_details['name'] + ' 처리 실패: ' + str(error), flush=True)

    for sector in config['sectors']:
        issues = [i for i in report['issues'] if i['sector'] == sector]
        names = {s['name'] for i in issues for s in i['sources']}
        regions = {s['region'] for i in issues for s in i['sources']}
        warnings = []
        if len(names) == 1 and len(issues) >= 2:
            warnings.append('이번 선정 결과는 ' + next(iter(names)) + ' 1곳에 집중됐습니다.')
        if issues and not any(i['label'] in ('복수 출처 대조·자동', '공식 원문 대조·자동') for i in issues):
            warnings.append('확보한 근거에서 복수·공식 출처 대조 조건을 충족한 이슈가 없습니다.')
        if issues and '해외' not in regions and any(a.region == '해외' for a in chosen[sector]):
            warnings.append('해외 후보를 검토했지만 이번 선정 결과에는 포함되지 않았습니다.')
        report['quality_warnings'][sector] = warnings
    return report
