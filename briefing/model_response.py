"""Structured generation and safe diagnostics; never repair or log model facts."""
import json
import re


FINISH_REASONS = frozenset({
    'STOP', 'MAX_TOKENS', 'FINISH_REASON_UNSPECIFIED', 'SAFETY', 'RECITATION',
    'LANGUAGE', 'OTHER', 'BLOCKLIST', 'PROHIBITED_CONTENT', 'SPII',
    'MALFORMED_FUNCTION_CALL', 'IMAGE_SAFETY', 'IMAGE_PROHIBITED_CONTENT',
    'IMAGE_OTHER', 'NO_IMAGE', 'IMAGE_RECITATION', 'UNEXPECTED_TOOL_CALL',
    'TOO_MANY_TOOL_CALLS', 'MISSING_THOUGHT_SIGNATURE', 'MALFORMED_RESPONSE',
    'ESCALATION', 'PUP_LIMITED_DISABLED', 'CONTINUATION',
})
BLOCK_REASONS = frozenset({'SAFETY', 'OTHER', 'BLOCKLIST', 'PROHIBITED_CONTENT', 'IMAGE_SAFETY'})

REVIEW_REASONS = ('target_met', 'few_relevant', 'duplicate_events', 'insufficient_evidence', 'no_material_update')


def isolate_repairs(result, candidates):
    """Quarantine inconsistent repair pairs. Never guess a ref from position or title."""
    expected = {d['ref']: d['sector'] for d in candidates}
    decisions = {ref: [] for ref in expected}
    linked = {ref: [] for ref in expected}
    raw = result.get('repair_resolutions')
    for row in raw if isinstance(raw, list) else ():
        ref = row.get('ref') if isinstance(row, dict) else None
        if isinstance(ref, str) and ref in decisions:
            decisions[ref].append(row)
    ordinary = []
    unknown = 0
    for issue in result['issues']:
        ref = issue.get('repair_ref')
        if ref is None or ref == '':
            ordinary.append(issue)
        elif isinstance(ref, str) and ref in linked:
            linked[ref].append(issue)
        else:
            unknown += 1
    exclusions = ('out_of_scope', 'not_material', 'duplicate', 'unsupported', 'cannot_match_source')
    valid, invalid = [], []
    for ref, sector in expected.items():
        rows, issues = decisions[ref], linked[ref]
        decision = rows[0] if len(rows) == 1 else {}
        if (decision.get('action') == 'corrected' and decision.get('reason') == 'corrected'
                and len(issues) == 1 and issues[0]['sector'] == sector):
            ordinary.extend(issues)
        elif not (decision.get('action') == 'discarded' and decision.get('reason') in exclusions and not issues):
            invalid.append(ref)
            continue
        valid.append(decision)
    result['issues'] = ordinary
    result['repair_resolutions'] = valid
    return invalid, unknown


def sector_review_rows(raw, sectors, articles):
    """Keep only supplied, sector-eligible candidate IDs. Report metadata defects separately."""
    groups = {s: [] for s in sectors}
    warnings = {s: set() for s in sectors}
    eligible = {a.id: a.sectors for a in articles}
    for row in raw if isinstance(raw, list) else []:
        sector = row.get('sector') if isinstance(row, dict) else None
        if not isinstance(sector, str) or sector not in groups:
            warnings.setdefault('_unassigned', set()).add('unknown_sector_or_row')
            continue
        groups[sector].append(row)
    reviews = {}
    for sector, rows in groups.items():
        problems = warnings[sector]
        if not rows:
            problems.add('missing_review')
        if len(rows) > 1:
            problems.add('duplicate_review')
        ids = {}
        reasons = set()
        for row in rows:
            reason = row.get('reason')
            if reason in REVIEW_REASONS:
                reasons.add(reason)
            else:
                problems.add('invalid_reason')
            values = row.get('relevant_ids')
            if not isinstance(values, list):
                problems.add('invalid_id_list')
                continue
            for aid in values:
                if not isinstance(aid, str) or aid not in eligible:
                    problems.add('unknown_article_id')
                elif sector not in eligible[aid]:
                    problems.add('ineligible_article_id')
                else:
                    ids[aid] = None
        reviews[sector] = {'sector': sector, 'relevant_ids': list(ids),
                           'reason': next(iter(reasons)) if len(reasons) == 1 else 'unknown'}
    return reviews, {s: sorted(v) for s, v in warnings.items() if v}


def api_error_diagnostics(raw):
    """Classify a bounded Google error body without exporting its free-form text."""
    info = {'api_status': 'UNKNOWN', 'error_reason': 'unknown', 'api_fields': []}
    try:
        if len(raw) > 32768:
            return info
        envelope = json.loads(raw)
        error = envelope.get('error') if isinstance(envelope, dict) else None
        if not isinstance(error, dict):
            return info
    except (ValueError, TypeError, RecursionError):
        return info
    status = error.get('status')
    statuses = {'INVALID_ARGUMENT', 'FAILED_PRECONDITION', 'UNAUTHENTICATED', 'PERMISSION_DENIED',
                'RESOURCE_EXHAUSTED', 'NOT_FOUND', 'INTERNAL', 'UNAVAILABLE', 'DEADLINE_EXCEEDED'}
    if isinstance(status, str) and status in statuses:
        info['api_status'] = status
    message = error.get('message', '')
    message = message.lower() if isinstance(message, str) else ''
    reasons, fields = set(), set()
    details = error.get('details', [])
    for detail in details if isinstance(details, list) else []:
        if not isinstance(detail, dict):
            continue
        reason = detail.get('reason')
        if isinstance(reason, str):
            reasons.add(reason)
        violations = detail.get('fieldViolations', [])
        for violation in violations if isinstance(violations, list) else []:
            if isinstance(violation, dict) and isinstance(violation.get('field'), str):
                field = violation['field'].lower().replace('_', '')
                for prefix in ('generationConfig.responseJsonSchema', 'generationConfig.responseSchema',
                               'generationConfig.maxOutputTokens', 'contents', 'systemInstruction'):
                    if field == prefix.lower() or field.startswith((prefix.lower() + '.', prefix.lower() + '[')):
                        fields.add(prefix)
    info['api_fields'] = sorted(fields)
    if 'API_KEY_INVALID' in reasons or 'api key not valid' in message or 'api key expired' in message:
        info['error_reason'] = 'api_key_invalid'
    elif reasons & {'API_KEY_SERVICE_BLOCKED', 'SERVICE_DISABLED', 'CONSUMER_INVALID'}:
        info['error_reason'] = 'access_denied'
    elif status == 'FAILED_PRECONDITION' or reasons & {'BILLING_DISABLED', 'LOCATION_POLICY_VIOLATED'}:
        info['error_reason'] = 'precondition_failed'
    elif status == 'PERMISSION_DENIED' or status == 'UNAUTHENTICATED':
        info['error_reason'] = 'access_denied'
    elif status == 'RESOURCE_EXHAUSTED':
        info['error_reason'] = 'quota_exceeded'
    elif status == 'NOT_FOUND':
        info['error_reason'] = 'model_not_found'
    elif status == 'INVALID_ARGUMENT':
        schema_mentioned = 'schema' in message or 'generationconfig' in message
        if schema_mentioned and re.search(r'too many states|too much branching|maximum allowed nesting depth|too complex|schema complexity|exceeds.{0,60}complexity', message):
            info['error_reason'] = 'schema_complexity'
        elif any('Schema' in field for field in fields) or (
                any(x in message for x in ('responsejsonschema', 'response_json_schema', 'response schema', 'response_schema'))
                and any(x in message for x in ('not supported', 'unsupported', 'unknown name', 'invalid', 'not enabled'))):
            info['error_reason'] = 'schema_invalid'
        elif re.search(r'input.{0,50}(too long|exceed)|token count.{0,50}exceed', message):
            info['error_reason'] = 'input_too_large'
        else:
            info['error_reason'] = 'request_invalid'
    return info


def basic_schema(schema):
    """Avoid multiplying grammar states with nested bounds/enums; validate locally."""
    result = {k: v for k, v in schema.items() if k not in {'enum', 'minimum', 'maximum', 'minItems', 'maxItems'}}
    if 'properties' in result:
        result['properties'] = {name: basic_schema(value) for name, value in result['properties'].items()}
    if 'items' in result:
        result['items'] = basic_schema(result['items'])
    return result


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('duplicate key')
        result[key] = value
    return result


def _invalid_constant(_value):
    raise ValueError('non-JSON constant')


def parse_response(result):
    """Return (object or None, allowlisted diagnostics, retryable technical error)."""
    info = {'finish_reason': 'MISSING', 'output_chars': 0, 'parse_status': 'invalid_envelope'}
    if not isinstance(result, dict):
        return None, info, True
    usage = result.get('usageMetadata')
    if isinstance(usage, dict):
        for source, target in (('promptTokenCount', 'prompt_tokens'),
                               ('candidatesTokenCount', 'output_tokens'),
                               ('thoughtsTokenCount', 'thought_tokens')):
            if type(usage.get(source)) is int and usage[source] >= 0:
                info[target] = usage[source]
    feedback = result.get('promptFeedback')
    block = feedback.get('blockReason') if isinstance(feedback, dict) else None
    if block and block != 'BLOCK_REASON_UNSPECIFIED':
        info.update(block_reason=block if isinstance(block, str) and block in BLOCK_REASONS else 'UNKNOWN',
                    parse_status='blocked_prompt')
        return None, info, False
    candidates = result.get('candidates')
    if not isinstance(candidates, list) or not candidates or not isinstance(candidates[0], dict):
        info['parse_status'] = 'missing_candidate'
        return None, info, True
    candidate = candidates[0]
    finish = candidate.get('finishReason')
    info['finish_reason'] = (finish if isinstance(finish, str) and finish in FINISH_REASONS
                             else 'MISSING' if not finish else 'UNKNOWN')
    content = candidate.get('content')
    parts = content.get('parts') if isinstance(content, dict) else None
    text = ''.join(p['text'] for p in parts if isinstance(p, dict)
                   and not p.get('thought') and isinstance(p.get('text'), str)) if isinstance(parts, list) else ''
    info['output_chars'] = len(text)
    if finish != 'STOP':
        info['parse_status'] = 'unfinished_response'
        # Never retry safety/recitation/unknown policy stops or accept partial JSON.
        return None, info, info['finish_reason'] in {
            'MISSING', 'FINISH_REASON_UNSPECIFIED', 'MAX_TOKENS', 'MALFORMED_RESPONSE'}
    text = text.strip().lstrip('\ufeff').strip()
    fenced = re.fullmatch(r'```(?:json)?\s*\n([\s\S]*?)\n```', text, flags=re.IGNORECASE)
    if fenced:
        text = fenced.group(1).strip()
    if not text:
        info['parse_status'] = 'empty_text'
        return None, info, True
    try:
        data = json.loads(text, object_pairs_hook=_unique_object, parse_constant=_invalid_constant)
    except json.JSONDecodeError as error:
        info.update(parse_status='invalid_json', json_line=error.lineno, json_column=error.colno)
        return None, info, True
    except (ValueError, RecursionError):
        info['parse_status'] = 'invalid_json'
        return None, info, True
    if not isinstance(data, dict):
        info['parse_status'] = 'not_object'
        return None, info, True
    info['parse_status'] = 'ok_fenced' if fenced else 'ok'
    return data, info, False


def group_schema(sectors, max_issues, rejected_drafts=None, contextual=False):
    """Supported JSON Schema subset; factual verification remains in core.py."""
    def obj(properties, required=None):
        return {'type': 'object', 'properties': properties,
                'required': list(properties) if required is None else required, 'additionalProperties': False}

    def enum(values):
        return {'type': 'string', 'enum': list(values)}

    issue = obj({
        'sector': enum(sectors), 'title_ko': {'type': 'string'},
        'summary_ko': {'type': 'array', 'items': {'type': 'string'}, 'minItems': 1, 'maxItems': 3},
        'importance': {'type': 'integer', 'minimum': 2 if contextual else 3, 'maximum': 5},
        'comparison': enum(['single', 'same_fact', 'related', 'conflict']),
        'evidence': {'type': 'array', 'minItems': 1, 'maxItems': 6, 'items': obj({
            'article_id': {'type': 'string'},
            'quote': {'type': 'string', 'description': ('Supplied passage label or exact source substring' if contextual
                                                       else 'Exact supplied source substring, 12-200 characters')},
            'origin_group': {'type': 'string'},
        })},
    })
    result = obj({
        'reviewed_sectors': {'type': 'array', 'items': enum(sectors),
                             'minItems': len(sectors), 'maxItems': len(sectors)},
        'issues': {'type': 'array', 'items': issue},
    })
    if max_issues is not None:
        result['properties']['issues']['maxItems'] = max_issues
    if contextual:
        for name in ('scope_quote', 'event_type', 'policy_stage'):
            issue['properties'][name] = {'type': 'string'}
            issue['required'].append(name)
        result['properties']['sector_reviews'] = {'type': 'array', 'items': obj({
            'sector': {'type': 'string'}, 'relevant_ids': {'type': 'array', 'items': {'type': 'string'}},
            'reason': {'type': 'string'},
        })}
        result['required'].append('sector_reviews')
    if rejected_drafts:
        refs = [d['ref'] for d in rejected_drafts]
        issue['properties']['repair_ref'] = enum(refs)  # Optional on ordinary accepted drafts.
        result['properties']['repair_resolutions'] = {
            'type': 'array', 'minItems': len(refs), 'maxItems': len(refs), 'items': obj({
                'ref': enum(refs), 'action': enum(['corrected', 'discarded']),
                'reason': enum(['corrected', 'out_of_scope', 'not_material', 'duplicate',
                                'unsupported', 'cannot_match_source']),
            })}
        result['required'].append('repair_resolutions')
    return result
