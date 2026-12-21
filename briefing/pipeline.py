"""Sector-isolated selection with two bounded model passes per broad group."""
from dataclasses import replace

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


def eligible_audit_rows(rows, anchors, discarded, sector, report):
    """A rejected draft cannot re-enter as an ordinary, unreferenced audit issue."""
    kept = []
    for row in rows:
        if row.get('repair_ref'):
            # Only a paired correction can pass the independent checks below.
            kept.append(row)
            continue
        evidence = row.get('evidence')
        ids = {e['article_id'] for e in evidence if isinstance(e, dict)
               and isinstance(e.get('article_id'), str)} if isinstance(evidence, list) else set()
        if not anchors or (ids & discarded and not ids & anchors):
            report['rejected'] += 1
            report.setdefault('filtered_issues', []).append({
                'sector': sector, 'stage': 'audit',
                'reason': 'discarded_draft_repeated' if ids & discarded else 'no_ordinary_anchor'})
            continue
        kept.append(row)
    return kept


def recover_audit_candidates(config, report, model, evidence, candidates, citation_repairs, audited, unresolved, conflicts):
    """Spend one grouped recovery call on grounded new drafts and attempted citation repairs."""
    if not config.get('audit_recovery_groups') or not (candidates or citation_repairs):
        return
    batch = []
    original_results = {}
    counts = {}
    for candidate, outcome in citation_repairs:
        sector = candidate['sector']
        if config.get('max_issues_per_sector') and counts.get(sector, 0) >= config['max_issues_per_sector']:
            conflicts.add(sector)
            continue
        ref = f'repair-{len(batch) + 1}'
        original_results[ref] = outcome
        batch.append({**candidate, 'ref': ref, 'passage_labels_required': True})
        counts[sector] = counts.get(sector, 0) + 1
    for sector, options in candidates.items():
        seen = {i for r in batch if r['sector'] == sector for i in r['known_article_ids']}
        for issue in options:
            ids = set(issue['article_ids'])
            if ids & seen:
                continue
            if config.get('max_issues_per_sector') and counts.get(sector, 0) >= config['max_issues_per_sector']:
                conflicts.add(sector)
                continue
            batch.append({'sector': sector, 'ref': 'repair-' + str(len(batch) + 1),
                          'title_ko': issue['title'], 'summary_ko': issue['summary'],
                          'known_article_ids': sorted(ids), 'problems': ['독립 검수 필요: 원문과 산업 범위를 재확인'],
                          'previous_evidence': issue['evidence']})
            seen.update(ids)
            counts[sector] = counts.get(sector, 0) + 1
    if not batch:
        return
    sectors = list(dict.fromkeys(r['sector'] for r in batch))
    ids = {i for r in batch for i in r['known_article_ids']}
    articles = [a for a in evidence if a.id in ids]
    log = {'sectors': sectors, 'candidates': len(batch), 'verified': 0, 'discarded': 0,
           'unresolved': [], 'status': 'pending'}
    report.setdefault('audit_recovery', []).append(log)
    print(f'기사 연결·원문 인용 미확인 {len(sectors)}개 부문, 후보 {len(batch)}건만 발송 전 추가 검수', flush=True)
    try:
        raw = model.recover_audit(articles, sectors, config, batch)
    except (ServiceError, ValueError) as error:
        log.update(status='failed', error=str(error), unresolved=sectors)
        return
    decisions = {r['ref']: r['action'] for r in raw.get('repair_resolutions', [])}
    for sector in sectors:
        complete = sector not in conflicts
        for candidate in (r for r in batch if r['sector'] == sector):
            ref = candidate['ref']
            if decisions.get(ref) == 'discarded':
                log['discarded'] += 1
                if ref in original_results:
                    original_results[ref]['outcome'] = 'discarded'
                report.setdefault('filtered_issues', []).append(
                    {'sector': sector, 'stage': 'recovery', 'repair_ref': ref, 'reason': 'independently_discarded',
                     'known_article_ids': candidate['known_article_ids'],
                     'decision': next((r.get('reason') for r in raw['repair_resolutions'] if r['ref'] == ref), None)})
                continue
            rows = [i for i in raw['issues'] if i['sector'] == sector and i.get('repair_ref') == ref]
            accepted, rejected = validate_stage(rows, articles, sector, config, report, 'recovery')
            report['rejected'] += rejected
            if (decisions.get(ref) != 'corrected' or len(accepted) != 1
                    or not set(accepted[0]['article_ids']).intersection(candidate['known_article_ids'])):
                complete = False
                continue
            audited.append(accepted[0])
            if ref in original_results:
                original_results[ref]['outcome'] = 'corrected'
            report['sector_progress'][sector]['audited'] += 1
            log['verified'] += 1
        if complete:
            report['sector_errors'].pop(sector, None)
            unresolved.discard(sector)
        else:
            log['unresolved'].append(sector)
    log['status'] = 'partial' if log['unresolved'] else 'complete'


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
        contextual = config.get('screening_mode') == 'contextual'
        if contextual:
            picked_for = {}
            for sector in sectors:
                for a in chosen[sector]:
                    picked_for.setdefault(a.id, []).append(sector)
            selected = [replace(a, sectors=picked_for[a.id]) for a in selected]
        scenario = config.get('scenario_mode', False)
        maximum = None if scenario else min(group_details['max_issues'], len(sectors) * config['max_issues_per_sector'])
        try:
            print(group_details['name'] + ' 부문별 선정·요약 중...', flush=True)
            raw = model.group_request(selected, sectors, config, maximum)
            for review in raw.get('sector_reviews', []):
                report.setdefault('semantic_reviews', {}).setdefault(review['sector'], {})['selection'] = review
            failed_reviews = raw.get('unresolved_sector_reviews', []) if contextual else []
            if failed_reviews:
                for sector in failed_reviews:
                    report['sector_errors'][sector] = '후보 목록 재검토 후에도 관련 기사 판정 미확인'
                sectors = [s for s in sectors if s not in failed_reviews]
                if not sectors:
                    continue
                selected = [a for a in selected if any(s in a.sectors for s in sectors)]
                if maximum is not None:
                    maximum = min(maximum, len(sectors) * config['max_issues_per_sector'])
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
                    if maximum is not None and len(pending) >= maximum:
                        unresolved_sectors.add(sector)
                        report['sector_errors'][sector] = '탈락 초안 재검토 개수 상한 도달'
                        continue
                    ref = f'repair-{len(pending) + 1}'
                    candidate = repair_candidate(row, sector, selected, ref, problems)
                    if scenario and not candidate['known_article_ids']:
                        # No admissible source for this draft. Do not allow the model to
                        # "correct" the claim by attaching an unrelated replacement.
                        report.setdefault('filtered_issues', []).append({
                            'sector': sector, 'stage': 'selection', 'reason': 'no_eligible_source'})
                        continue
                    pending.append(candidate)
                    report.setdefault('rejected_candidates', []).append({
                        'sector': sector, 'ref': ref, 'title_ko': candidate['title_ko'],
                        'importance': row['importance'] if type(row.get('importance')) is int else 0,
                        'known_article_ids': candidate['known_article_ids'], 'problems': problems})
                    for d in report['validation_rejections'][before:]:
                        d['repair_ref'] = ref
            # Enforce the total cap even if a provider ignores it. No quota is filled.
            limited = diversify_issues(drafts, maximum)
            for item in drafts:
                if item not in limited:
                    report['sector_progress'][item['sector']]['limit_removed'] += 1
            drafts = limited
            # First-pass article IDs can be relevant even when the model drafted only
            # one event. Revisit unused IDs within the existing, source-checked audit.
            reserves = {}
            if contextual:
                by_id = {a.id: a for a in selected}
                occupied = {i for d in drafts for i in d['article_ids']}
                occupied.update(i for row in pending for i in row['known_article_ids'])
                # Out-of-scope or unsupported rejected rows are not fresh candidates.
                for issue in raw['issues']:
                    evidence = issue.get('evidence')
                    if isinstance(evidence, list):
                        occupied.update(e['article_id'] for e in evidence
                                        if isinstance(e, dict) and isinstance(e.get('article_id'), str))
                for row in raw.get('sector_reviews', []):
                    sector = row['sector']
                    drafted = sum(d['sector'] == sector for d in drafts)
                    if not scenario and drafted >= config['target_min_issues_per_sector']:
                        continue
                    ids = [i for i in dict.fromkeys(row['relevant_ids']) if i not in occupied and i in by_id]
                    if ids:
                        reserves[sector] = ids if scenario else ids[:config['max_issues_per_sector'] - drafted]
            if not drafts and not pending and not reserves:
                continue
            review = {a.url: a for a in selected}
            for sector in sectors:
                items = [i for i in drafts if i['sector'] == sector]
                items += [{'title': by_id[i].title, 'article_ids': [i]} for i in reserves.get(sector, [])]
                counterparts, checks = collect_corroboration(items, pool, sources, config, sector, start, end, http)
                extra = [a for a in counterparts if a.url not in review]
                extra = enrich(extra, sources, config, http) if extra else []
                for a in extra:
                    review.setdefault(a.url, a)
                report['crosschecks'][sector] = checks
            print(group_details['name'] + ' 출처 대조·2차 검수 중...', flush=True)
            if pending:
                print(f'1차 검증 탈락 초안 {len(pending)}건도 같은 검수 호출에서 재검토합니다.', flush=True)
            audited_raw = model.group_request(list(review.values()), sectors, config, maximum, drafts=drafts, rejected_drafts=pending, **({'reserve_ids': reserves} if reserves else {}))
            for sector_review in audited_raw.get('sector_reviews', []):
                report.setdefault('semantic_reviews', {}).setdefault(sector_review['sector'], {})['audit'] = sector_review
            pending_lookup = {d['ref']: d for d in pending}
            resolutions = {d['ref']: d for d in audited_raw.get('repair_resolutions', [])}
            repaired_refs = set()
            audited = []
            recovery_candidates = {}
            conflicts = set(unresolved_sectors)
            citation_failures = set()
            citation_repairs = []
            for sector in sectors:
                rows = [i for i in audited_raw['issues'] if i['sector'] == sector]
                if scenario:
                    rows = [i for i in rows if type(i.get('importance')) is not int
                            or i['importance'] not in (1, 2)]
                anchors = {a for i in drafts if i['sector'] == sector for a in i['article_ids']}
                anchors.update(reserves.get(sector, []))
                discarded = {i for d in pending if d['sector'] == sector
                             and resolutions.get(d['ref'], {}).get('action') == 'discarded'
                             for i in d['known_article_ids']}
                if scenario:
                    rows = eligible_audit_rows(rows, anchors, discarded, sector, report)
                before = len(report.get('validation_rejections', []))
                accepted, rejected = validate_stage(rows, list(review.values()), sector, config, report, 'audit')
                for diagnostic in report['validation_rejections'][before:]:
                    row = rows[diagnostic['issue_index'] - 1]
                    ref = row.get('repair_ref')
                    if ref:
                        diagnostic['repair_ref'] = ref
                        if diagnostic['reason'] in {'원문에 없는 근거', '사업 관련성 근거 확인 실패'}:
                            citation_failures.add(ref)
                    elif scenario and diagnostic['reason'] in {'원문에 없는 근거', '사업 관련성 근거 확인 실패', '분야가 다른 기사'}:
                        # Include failed reserve citations even when a sibling issue passed.
                        ref = f"audit-{len(citation_repairs) + 1}"
                        candidate = repair_candidate(row, sector, selected, ref, [diagnostic['reason']])
                        ids = (set(candidate['known_article_ids']) & anchors) - discarded
                        if ids:
                            candidate['known_article_ids'] = sorted(ids)
                            record = {'sector': sector, 'ref': ref, 'outcome': 'still_invalid'}
                            report.setdefault('repair_results', []).append(record)
                            citation_repairs.append((candidate, record))
                            unresolved_sectors.add(sector)
                            report['sector_errors'][sector] = '검수 원문 인용 확인 실패'
                report['rejected'] += rejected
                anchored = []
                unlinked = []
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
                        if not ref:
                            unlinked.append(item)
                        report.setdefault('validation_rejections', []).append({
                            'sector': sector, 'stage': 'audit', 'issue_index': index,
                            'reason': '1차 선정 이슈와 연결되는 기사 ID 없음'})
                report['rejected'] += len(accepted) - len(anchored)
                audit_review = report.get('semantic_reviews', {}).get(sector, {}).get('audit', {})
                if not rows and audit_review.get('partial_metadata') and anchors:
                    # An incomplete review plus silence cannot establish a deliberate exclusion.
                    report['sector_errors'][sector] = '후보의 최종 검토 결과 미확인'
                    unresolved_sectors.add(sector)
                    recovery_candidates[sector] = [d for d in drafts if d['sector'] == sector]
                    if reserves.get(sector):
                        conflicts.add(sector)
                if rows and not anchored:
                    report['sector_errors'][sector] = '검수 결과의 근거 또는 기존 이슈 연결 확인 실패'
                    unresolved_sectors.add(sector)
                    # Do not revive an explicit discard. Only recheck new, locally grounded
                    # audit rows or an original draft when its final citation was malformed.
                    targeted = any(c['sector'] == sector for c, _ in citation_repairs)
                    options = unlinked + ([d for d in drafts if d['sector'] == sector] if rejected and not targeted else [])
                    eligible = [i for i in options if not (set(i['article_ids']) & discarded)]
                    if len(eligible) < len(options):
                        conflicts.add(sector)
                    if eligible:
                        recovery_candidates[sector] = eligible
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
                record = {'sector': sector, 'ref': ref, 'outcome': outcome}
                report.setdefault('repair_results', []).append(record)
                if outcome == 'still_invalid':
                    if candidate['known_article_ids'] and (scenario or
                            (resolution.get('action') == 'corrected' and ref in citation_failures)):
                        citation_repairs.append((candidate, record))
                    else:
                        conflicts.add(sector)
            recover_audit_candidates(config, report, model, list(review.values()), recovery_candidates,
                                     citation_repairs, audited, unresolved_sectors, conflicts)
            limited = diversify_issues(audited, maximum)
            for item in audited:
                if item not in limited:
                    report['sector_progress'][item['sector']]['limit_removed'] += 1
            for issue in limited:
                if not scenario and set(issue['article_ids']) & used_ids:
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
        if config.get('screening_mode') == 'contextual' and not config.get('scenario_mode'):
            minimum = config.get('target_min_issues_per_sector', 3)
            progress = report['sector_progress'][sector]
            review_reason = report.get('semantic_reviews', {}).get(sector, {}).get('selection', {}).get('reason')
            if review_reason not in {'few_relevant', 'no_material_update', 'duplicate_events', 'insufficient_evidence'}:
                review_reason = 'selected_below_target'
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
                           review_reason if len(issues) < minimum else 'target_met')}
    return report
