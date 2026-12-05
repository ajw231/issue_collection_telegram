"""Sector-isolated selection with two bounded model passes per broad group."""
from .core import choose_review_candidates, diversify_issues, validate_issues
from .services import ServiceError, collect_corroboration, enrich


def validate_stage(rows, articles, sector, config, report, stage):
    diagnostics = []
    accepted, rejected = validate_issues({'issues': rows}, articles, sector, config, diagnostics=diagnostics)
    report.setdefault('validation_rejections', []).extend({**d, 'stage': stage} for d in diagnostics)
    return accepted, rejected


def repair_candidate(row, sector, articles, ref, problems):
    available = {a.id for a in articles if sector in a.sectors}
    evidence = row.get('evidence', [])
    evidence = evidence if isinstance(evidence, list) else []
    known = sorted({e['article_id'] for e in evidence if isinstance(e, dict)
                    and isinstance(e.get('article_id'), str) and e['article_id'] in available})
    summaries = row.get('summary_ko', [])
    summaries = summaries if isinstance(summaries, list) else []
    return {'ref': ref, 'sector': sector, 'title_ko': str(row.get('title_ko', ''))[:250],
            'summary_ko': [s[:450] for s in summaries[:3] if isinstance(s, str)],
            'known_article_ids': known, 'problems': problems}


def source_available(sector, sources, coverage):
    core_ids = {s['id'] for s in sources if sector in s['sectors'] and not s.get('supplemental')}
    return any(row['id'] in core_ids and (row['status'] != 'failed' or
               any(q['sector'] == sector and q['status'] == 'ok' for q in row.get('sector_searches', []))) for row in coverage)


def build_groups(config, sources, start, end, http, pool, articles, coverage, report, model):
    chosen = {}
    primary_sources = {s['id'] for s in sources if not s.get('supplemental')}
    for sector, details in config['sectors'].items():
        chosen[sector] = choose_review_candidates(articles, sector, config, primary_sources)
        counts = {}
        for a in chosen[sector]:
            row = counts.setdefault(a.source_name, {'region': a.region, 'candidates': 0})
            row['candidates'] += 1
            row[a.evidence_scope] = row.get(a.evidence_scope, 0) + 1
        report['input_source_stats'][sector] = counts
        report.setdefault('sector_progress', {})[sector] = {
            'collected': sum(sector in a.sectors for a in pool), 'reviewed': len(chosen[sector]),
            'drafts': 0, 'audited': 0, 'duplicates_removed': 0, 'limit_removed': 0, 'selected': 0}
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
            for review in raw.get('sector_reviews', []):
                report.setdefault('semantic_reviews', {}).setdefault(review['sector'], {})['selection'] = review
            drafts, pending, unresolved_sectors = [], [], set()
            for sector in sectors:
                rows = [i for i in raw['issues'] if i['sector'] == sector]
                report['sector_progress'][sector]['drafts'] = len(rows)
                for index, row in enumerate(rows, 1):
                    before = len(report.get('validation_rejections', []))
                    accepted, rejected = validate_stage([row], selected, sector, config, report, 'selection')
                    report['rejected'] += rejected
                    drafts.extend(accepted)
                    if not rejected:
                        continue
                    problems = [d['reason'] for d in report['validation_rejections'][before:]]
                    for d in report['validation_rejections'][before:]:
                        d['issue_index'] = index
                    if any(p in {'여행업과 무관한 정치행사 이동', '금융소비자 이슈 제외', '소비재 범위 밖 이슈', '소비재와 무관한 가상자산 시황'} for p in problems):
                        report.setdefault('filtered_issues', []).append({'sector': sector, 'stage': 'selection', 'reason': 'out_of_scope'})
                        continue
                    if len(pending) >= maximum:
                        unresolved_sectors.add(sector)
                        report['sector_errors'][sector] = '탈락 초안 재검토 개수 상한 도달'
                        continue
                    ref = f'repair-{len(pending) + 1}'
                    candidate = repair_candidate(row, sector, selected, ref, problems)
                    pending.append(candidate)
                    report.setdefault('rejected_candidates', []).append({
                        'sector': sector, 'ref': ref, 'title_ko': candidate['title_ko'],
                        'known_article_ids': candidate['known_article_ids'], 'problems': problems})
                    for d in report['validation_rejections'][before:]:
                        d['repair_ref'] = ref
            # Enforce the total cap even if a provider ignores it. No quota is filled.
            limited = diversify_issues(drafts, maximum)
            for item in drafts:
                if item not in limited:
                    report['sector_progress'][item['sector']]['limit_removed'] += 1
            drafts = limited
            if not drafts and not pending:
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
            if pending:
                print(f'1차 검증 탈락 초안 {len(pending)}건도 같은 검수 호출에서 재검토합니다.', flush=True)
            audited_raw = model.group_request(list(review.values()), sectors, config, maximum, drafts=drafts, rejected_drafts=pending)
            for sector_review in audited_raw.get('sector_reviews', []):
                report.setdefault('semantic_reviews', {}).setdefault(sector_review['sector'], {})['audit'] = sector_review
            pending_lookup = {d['ref']: d for d in pending}
            resolutions = {d['ref']: d for d in audited_raw.get('repair_resolutions', [])}
            repaired_refs = set()
            audited = []
            for sector in sectors:
                rows = [i for i in audited_raw['issues'] if i['sector'] == sector]
                accepted, rejected = validate_stage(rows, list(review.values()), sector, config, report, 'audit')
                report['rejected'] += rejected
                anchors = {a for i in drafts if i['sector'] == sector for a in i['article_ids']}
                anchored = []
                for index, item in enumerate(accepted, 1):
                    ref = item.get('repair_ref')
                    if ref:
                        candidate = pending_lookup.get(ref)
                        matches = bool(candidate and candidate['sector'] == sector and
                                       resolutions.get(ref, {}).get('action') == 'corrected' and
                                       (not candidate['known_article_ids'] or set(item['article_ids']) & set(candidate['known_article_ids'])))
                        if matches:
                            repaired_refs.add(ref)
                    else:
                        matches = bool(set(item['article_ids']) & anchors)
                    if matches:
                        anchored.append(item)
                    else:
                        report.setdefault('validation_rejections', []).append({
                            'sector': sector, 'stage': 'audit', 'issue_index': index,
                            'reason': '1차 선정 이슈와 연결되는 기사 ID 없음'})
                report['rejected'] += len(accepted) - len(anchored)
                if rows and not anchored:
                    report['sector_errors'][sector] = '검수 결과의 근거 또는 기존 이슈 연결 확인 실패'
                    unresolved_sectors.add(sector)
                audited.extend(anchored)
                report['sector_progress'][sector]['audited'] = len(anchored)
            for candidate in pending:
                ref, sector = candidate['ref'], candidate['sector']
                resolution = resolutions.get(ref, {})
                if resolution.get('action') == 'discarded':
                    report.setdefault('filtered_issues', []).append({'sector': sector, 'stage': 'audit',
                        'repair_ref': ref, 'reason': resolution['reason']})
                    outcome = 'discarded'
                elif ref in repaired_refs:
                    outcome = 'corrected'
                else:
                    unresolved_sectors.add(sector)
                    report['sector_errors'][sector] = '탈락 초안 재검토 후에도 근거 검증 실패'
                    outcome = 'still_invalid'
                report.setdefault('repair_results', []).append({'sector': sector, 'ref': ref, 'outcome': outcome})
            limited = diversify_issues(audited, maximum)
            for item in audited:
                if item not in limited:
                    report['sector_progress'][item['sector']]['limit_removed'] += 1
            for issue in limited:
                if set(issue['article_ids']) & used_ids:
                    report['sector_progress'][issue['sector']]['duplicates_removed'] += 1
                    continue
                used_ids.update(issue['article_ids'])
                report['issues'].append(issue)
                if issue['sector'] not in unresolved_sectors:
                    report['sector_errors'].pop(issue['sector'], None)
        except (ServiceError, ValueError) as error:
            for sector in sectors:
                report['sector_errors'][sector] = str(error)
            print(group_details['name'] + ' 처리 실패: ' + str(error), flush=True)

    for sector in config['sectors']:
        issues = [i for i in report['issues'] if i['sector'] == sector]
        report['sector_progress'][sector]['selected'] = len(issues)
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
        if config.get('screening_mode') == 'contextual':
            minimum = config.get('target_min_issues_per_sector', 3)
            progress = report['sector_progress'][sector]
            report.setdefault('coverage_targets', {})[sector] = {
                'target_min': minimum, 'target_max': config['max_issues_per_sector'],
                'selected': len(issues), 'shortfall': max(0, minimum - len(issues)),
                'routed_candidates': progress['collected'], 'review_candidates': progress['reviewed'],
                'discovery_lanes': {lane: sum(lane in a.discovery.get(sector, []) for a in chosen[sector])
                                    for lane in ('official', 'policy', 'company', 'industry', 'feed')},
                'reason': ('processing_failed' if sector in report['sector_errors'] else
                           'candidate_shortage' if progress['reviewed'] < minimum else
                           'validation_filtered' if any(d['sector'] == sector for d in report.get('validation_rejections', [])) else
                           'deduplicated' if progress['duplicates_removed'] else
                           'selected_below_target' if len(issues) < minimum else 'target_met')}
    return report
