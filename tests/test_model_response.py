import io
import json
import os
from pathlib import Path
import unittest
from urllib.error import HTTPError
from unittest.mock import Mock, patch

from briefing.model_response import api_error_diagnostics, basic_schema, group_schema, parse_response
from briefing.services import ApiHttpError, Gemini, Http, ServiceError

CONFIG = json.loads((Path(__file__).resolve().parent.parent / 'config.json').read_text(encoding='utf-8'))


def response(text='{"ok":true}', finish='STOP'):
    return {'candidates': [{'finishReason': finish, 'content': {'parts': [{'text': text}]}}],
            'usageMetadata': {'promptTokenCount': 4338, 'candidatesTokenCount': 1001}}


class ResponseTests(unittest.TestCase):
    def test_only_complete_enclosing_fence_can_be_removed(self):
        data, info, retry = parse_response(response('```json\n{"ok":true}\n```'))
        self.assertEqual(data, {'ok': True})
        self.assertEqual(info['parse_status'], 'ok_fenced')
        self.assertFalse(retry)
        for text in ('{"ok":', '```json\n{"ok":true}', 'Here is JSON: {"ok":true}',
                     '{"ok":true} extra', '{"ok":true,"ok":false}', '{"x":NaN}', '[]'):
            with self.subTest(text=text):
                data, info, retry = parse_response(response(text))
                self.assertIsNone(data)
                self.assertTrue(retry)

    def test_valid_json_is_rejected_if_generation_did_not_finish(self):
        for reason in ('MAX_TOKENS', 'MALFORMED_RESPONSE', None):
            with self.subTest(reason=reason):
                data, info, retry = parse_response(response(finish=reason))
                self.assertIsNone(data)
                self.assertEqual(info['parse_status'], 'unfinished_response')
                self.assertTrue(retry)

    def test_blocked_or_unknown_stops_never_retry(self):
        for reason in ('SAFETY', 'RECITATION', 'SPII', 'BLOCKLIST', 'ESCALATION', 'secret-text'):
            with self.subTest(reason=reason):
                data, info, retry = parse_response(response(finish=reason))
                self.assertIsNone(data)
                self.assertFalse(retry)
                self.assertNotIn('secret-text', json.dumps(info))
        data, info, retry = parse_response({'promptFeedback': {'blockReason': 'SAFETY'}})
        self.assertIsNone(data)
        self.assertFalse(retry)
        self.assertEqual(info['parse_status'], 'blocked_prompt')

    def test_bad_envelopes_and_empty_answers_are_classified(self):
        for raw, status in (([], 'invalid_envelope'), ({}, 'missing_candidate'),
                            ({'candidates': [None]}, 'missing_candidate'),
                            (response(''), 'empty_text')):
            with self.subTest(status=status):
                data, info, retry = parse_response(raw)
                self.assertIsNone(data)
                self.assertTrue(retry)
                self.assertEqual(info['parse_status'], status)

    def test_diagnostics_contain_no_text_prompt_or_finish_message(self):
        raw = response('{"PRIVATE_ARTICLE":')
        raw['candidates'][0]['finishMessage'] = 'PRIVATE_PROVIDER_MESSAGE'
        raw['candidates'][0]['content']['parts'].insert(0, {'thought': True, 'text': 'PRIVATE_THOUGHT'})
        data, info, _ = parse_response(raw)
        self.assertIsNone(data)
        self.assertEqual(info['output_tokens'], 1001)
        self.assertEqual(info['finish_reason'], 'STOP')
        self.assertIn('json_column', info)
        self.assertNotIn('PRIVATE', json.dumps(info))

    def test_structured_schema_is_sent_on_group_calls(self):
        raw = {'reviewed_sectors': ['beauty', 'food'], 'issues': [],
               'sector_reviews': [{'sector': s, 'relevant_ids': [], 'reason': 'few_relevant'} for s in ('beauty', 'food')]}
        http = Mock()
        http.json.return_value = response(json.dumps(raw))
        with patch.dict(os.environ, {'GEMINI_API_KEY': 'test-key'}), patch('sys.stdout', new_callable=io.StringIO):
            Gemini(http, CONFIG).group_request([], ['beauty', 'food'], CONFIG, 8)
        generation = http.json.call_args.args[2]['generationConfig']
        schema = generation['responseJsonSchema']
        self.assertEqual(generation['responseMimeType'], 'application/json')
        self.assertEqual(generation['maxOutputTokens'], CONFIG['max_output_tokens'])
        self.assertEqual(schema['properties']['issues']['items']['properties']['sector']['type'], 'string')
        self.assertEqual(schema['required'], ['reviewed_sectors', 'issues', 'sector_reviews'])
        self.assertNotIn('responseSchema', generation)
        self.assertNotIn('tools', http.json.call_args.args[2])

    def test_audit_schema_requires_dispositions_but_repair_ref_is_optional(self):
        schema = group_schema(['beauty'], 8, [{'ref': 'repair-1'}])
        self.assertIn('repair_resolutions', schema['required'])
        issue = schema['properties']['issues']['items']
        self.assertNotIn('repair_ref', issue['required'])
        self.assertEqual(issue['properties']['repair_ref']['enum'], ['repair-1'])

    def test_server_and_format_errors_share_two_retries_across_four_tasks(self):
        http = Mock()
        http.json.side_effect = [ServiceError('HTTP 503'), response(), response('{"ok":'),
                                 response(), response(), response()]
        with patch.dict(os.environ, {'GEMINI_API_KEY': 'PRIVATE_KEY'}), \
                patch('briefing.services.time.sleep'), patch('sys.stdout', new_callable=io.StringIO) as log:
            client = Gemini(http, CONFIG)
            for _ in range(4):
                self.assertEqual(client.ask('PRIVATE_PROMPT'), {'ok': True})
            with self.assertRaisesRegex(ServiceError, '호출 상한'):
                client.ask('fifth')
        self.assertEqual((client.calls, client.attempts, client.retries), (4, 6, 2))
        self.assertEqual(len(client.responses), 6)
        self.assertNotIn('PRIVATE', log.getvalue() + json.dumps(client.responses))

    def test_blocked_response_uses_no_retry(self):
        http = Mock()
        http.json.return_value = response(finish='SAFETY')
        with patch.dict(os.environ, {'GEMINI_API_KEY': 'test-key'}), \
                patch('briefing.services.time.sleep') as sleep, patch('sys.stdout', new_callable=io.StringIO):
            client = Gemini(http, CONFIG)
            with self.assertRaisesRegex(ServiceError, '종료=SAFETY'):
                client.ask('test')
        self.assertEqual(http.json.call_count, 1)
        self.assertEqual(client.retries, 0)
        sleep.assert_not_called()

    def test_invalid_http_envelope_is_retried(self):
        http = Mock()
        http.json.side_effect = [ServiceError('JSON 응답 해석 실패'), response()]
        with patch.dict(os.environ, {'GEMINI_API_KEY': 'test-key'}), \
                patch('briefing.services.time.sleep'), patch('sys.stdout', new_callable=io.StringIO):
            client = Gemini(http, CONFIG)
            self.assertEqual(client.ask('test'), {'ok': True})
        self.assertEqual((client.calls, client.attempts, client.retries), (1, 2, 1))
        self.assertEqual(client.responses[0]['parse_status'], 'invalid_envelope')


class SchemaCompatibilityTests(unittest.TestCase):
    url = 'https://generativelanguage.googleapis.com/v1beta/models/gemini-3.5-flash-lite:generateContent'

    @staticmethod
    def error_body(message, status='INVALID_ARGUMENT', details=None):
        return json.dumps({'error': {'code': 400, 'status': status, 'message': message,
                                     'details': details or []}}).encode()

    def schema_error(self):
        return ApiHttpError(400, api_error_diagnostics(self.error_body(
            'The response schema produces a constraint with too many states for serving.')))

    def test_no_nested_array_bounds_or_enums_in_any_group_request_schema(self):
        def visit(schema):
            self.assertFalse({'enum', 'minItems', 'maxItems', 'minimum', 'maximum'} & schema.keys())
            for child in schema.get('properties', {}).values():
                visit(child)
            if 'items' in schema:
                visit(schema['items'])
        for sectors in (list(CONFIG['sectors'])[:6], list(CONFIG['sectors'])[6:]):
            for repairs in (None, [{'ref': 'repair-1'}], [{'ref': f'repair-{i}'} for i in range(1, 9)]):
                original = group_schema(sectors, 10, repairs)
                prepared = basic_schema(original)
                visit(prepared)
                self.assertEqual(prepared['required'], original['required'])
                self.assertIn('enum', original['properties']['issues']['items']['properties']['sector'])

    def test_google_error_body_is_classified_at_real_http_exception_boundary(self):
        body = self.error_body('The response schema produces too many states. PRIVATE_PROMPT PRIVATE_KEY')
        stream = io.BytesIO(body)
        http = Http()
        http.opener = Mock()
        http.opener.open.side_effect = HTTPError(self.url, 400, 'Bad Request', {}, stream)
        with self.assertRaises(ApiHttpError) as caught:
            http.json(self.url, ['generativelanguage.googleapis.com'], {'contents': []})
        self.assertTrue(stream.closed)
        self.assertEqual(str(caught.exception), 'HTTP 400')
        info = caught.exception.diagnostics
        self.assertEqual(info['api_status'], 'INVALID_ARGUMENT')
        self.assertEqual(info['error_reason'], 'schema_complexity')
        self.assertNotIn('PRIVATE', json.dumps(info))

    def test_non_google_error_body_is_not_read_or_exposed(self):
        http = Http()
        http.opener = Mock()
        url = 'https://api.telegram.org/botPRIVATE_TOKEN/sendMessage'
        stream = Mock()
        http.opener.open.side_effect = HTTPError(url, 400, 'PRIVATE', {}, stream)
        with self.assertRaises(ServiceError) as caught:
            http.json(url, ['api.telegram.org'], {})
        stream.read.assert_not_called()
        self.assertEqual(str(caught.exception), 'HTTP 400')

    def test_bad_or_oversized_error_bodies_are_not_exported(self):
        for body in (b'<html>PRIVATE</html>', b'x' * 32769, b'[]', b'null', b'{"error":[]}'):
            self.assertEqual(api_error_diagnostics(body)['error_reason'], 'unknown')
            self.assertNotIn('PRIVATE', str(api_error_diagnostics(body)))

    def test_bad_request_fields_are_allowlisted_and_sensitive_text_dropped(self):
        body = self.error_body('Invalid value', details=[{'fieldViolations': [
            {'field': 'generation_config.response_json_schema.properties.PRIVATE', 'description': 'PRIVATE'},
            {'field': 'contents[0].parts[0].text', 'description': 'PRIVATE'}, {'field': 'PRIVATE_KEY'}]}])
        info = api_error_diagnostics(body)
        self.assertEqual(info['error_reason'], 'schema_invalid')
        self.assertEqual(info['api_fields'], ['contents', 'generationConfig.responseJsonSchema'])
        self.assertNotIn('PRIVATE', json.dumps(info))

    def test_recognized_schema_rejection_changes_request_once_and_reuses_mode(self):
        http = Mock()
        http.json.side_effect = [ServiceError('HTTP 503'), self.schema_error()] + [response()] * 4
        with patch.dict(os.environ, {'GEMINI_API_KEY': 'PRIVATE_KEY'}), \
                patch('briefing.services.time.sleep'), patch('sys.stdout', new_callable=io.StringIO) as log:
            client = Gemini(http, CONFIG)
            schema = group_schema(['memory'], 3)
            for _ in range(4):
                self.assertEqual(client.ask('PRIVATE_PROMPT', schema), {'ok': True})
        payloads = [call.args[2] for call in http.json.call_args_list]
        self.assertIn('responseJsonSchema', payloads[0]['generationConfig'])
        self.assertIn('responseJsonSchema', payloads[1]['generationConfig'])
        for payload in payloads[2:]:
            self.assertNotIn('responseJsonSchema', payload['generationConfig'])
            self.assertEqual(payload['generationConfig']['responseMimeType'], 'application/json')
            self.assertEqual(payload['contents'], payloads[0]['contents'])
            self.assertNotIn('tools', payload)
        self.assertEqual((client.calls, client.attempts, client.retries), (4, 6, 2))
        self.assertEqual(client.responses[1]['recovery'], 'json_mode')
        self.assertNotIn('PRIVATE', json.dumps(client.responses) + log.getvalue())

    def test_unknown_auth_quota_and_non_schema_400_never_change_request(self):
        bodies = [self.error_body('API key not valid. Please pass a valid API key.'),
                  self.error_body('Free tier unavailable', 'FAILED_PRECONDITION'),
                  self.error_body('Input token count exceeds maximum'),
                  self.error_body('Bad parameter'), b'<html>Bad request</html>']
        errors = [ApiHttpError(400, api_error_diagnostics(b)) for b in bodies]
        errors += [ServiceError('HTTP 400'), ApiHttpError(429, self.schema_error().diagnostics),
                   ApiHttpError(403, self.schema_error().diagnostics)]
        for error in errors:
            with self.subTest(error=error), patch.dict(os.environ, {'GEMINI_API_KEY': 'test-key'}), \
                    patch('briefing.services.time.sleep') as sleep, patch('sys.stdout', new_callable=io.StringIO):
                http = Mock()
                http.json.side_effect = error
                client = Gemini(http, CONFIG)
                with self.assertRaises(ServiceError):
                    client.ask('test', group_schema(['memory'], 3))
                self.assertEqual(http.json.call_count, 1)
                self.assertFalse(client.schema_disabled)
                sleep.assert_not_called()

    def test_schema_rejection_after_shared_retry_budget_is_spent_stops(self):
        http = Mock()
        http.json.side_effect = [ServiceError('HTTP 503')] * 2 + [response(), self.schema_error()]
        with patch.dict(os.environ, {'GEMINI_API_KEY': 'test-key'}), \
                patch('briefing.services.time.sleep'), patch('sys.stdout', new_callable=io.StringIO):
            client = Gemini(http, CONFIG)
            client.ask('first')
            with self.assertRaisesRegex(ServiceError, '이미 소진'):
                client.ask('second', group_schema(['memory'], 3))
        self.assertEqual((client.attempts, client.retries), (4, 2))
        self.assertFalse(client.schema_disabled)

    def test_same_400_without_schema_does_not_repeat(self):
        http = Mock()
        http.json.side_effect = self.schema_error()
        with patch.dict(os.environ, {'GEMINI_API_KEY': 'test-key'}), \
                patch('briefing.services.time.sleep'), patch('sys.stdout', new_callable=io.StringIO):
            client = Gemini(http, CONFIG)
            with self.assertRaises(ServiceError):
                client.ask('test', group_schema(['memory'], 3))
        self.assertEqual((client.attempts, client.retries), (2, 1))

    def test_unrecognized_400_message_does_not_blame_credentials(self):
        http = Mock()
        http.json.side_effect = ServiceError('HTTP 400')
        with patch.dict(os.environ, {'GEMINI_API_KEY': 'test-key'}), patch('sys.stdout', new_callable=io.StringIO):
            with self.assertRaises(ServiceError) as caught:
                Gemini(http, CONFIG).ask('test')
        self.assertIn('상세 사유를 확인할 수 없습니다', str(caught.exception))
        self.assertNotIn('키 권한', str(caught.exception))
