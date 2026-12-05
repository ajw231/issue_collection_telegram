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


def group_schema(sectors, max_issues, rejected_drafts=None):
    """Supported JSON Schema subset; factual verification remains in core.py."""
    def obj(properties, required=None):
        return {'type': 'object', 'properties': properties,
                'required': list(properties) if required is None else required, 'additionalProperties': False}

    def enum(values):
        return {'type': 'string', 'enum': list(values)}

    issue = obj({
        'sector': enum(sectors), 'title_ko': {'type': 'string'},
        'summary_ko': {'type': 'array', 'items': {'type': 'string'}, 'minItems': 1, 'maxItems': 3},
        'importance': {'type': 'integer', 'minimum': 3, 'maximum': 5},
        'comparison': enum(['single', 'same_fact', 'related', 'conflict']),
        'evidence': {'type': 'array', 'minItems': 1, 'maxItems': 6, 'items': obj({
            'article_id': {'type': 'string'},
            'quote': {'type': 'string', 'description': 'Exact supplied source substring, 12-200 characters'},
            'origin_group': {'type': 'string'},
        })},
    })
    result = obj({
        'reviewed_sectors': {'type': 'array', 'items': enum(sectors),
                             'minItems': len(sectors), 'maxItems': len(sectors)},
        'issues': {'type': 'array', 'items': issue, 'maxItems': max_issues},
    })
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
