import io
import json
import os
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

from briefing.model_response import group_schema, parse_response
from briefing.services import Gemini, ServiceError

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
        raw = {'reviewed_sectors': ['beauty', 'food'], 'issues': []}
        http = Mock()
        http.json.return_value = response(json.dumps(raw))
        with patch.dict(os.environ, {'GEMINI_API_KEY': 'test-key'}), patch('sys.stdout', new_callable=io.StringIO):
            Gemini(http, CONFIG).group_request([], ['beauty', 'food'], CONFIG, 8)
        generation = http.json.call_args.args[2]['generationConfig']
        schema = generation['responseJsonSchema']
        self.assertEqual(generation['responseMimeType'], 'application/json')
        self.assertEqual(generation['maxOutputTokens'], 8000)
        self.assertEqual(schema['properties']['issues']['items']['properties']['sector']['enum'], ['beauty', 'food'])
        self.assertEqual(schema['required'], ['reviewed_sectors', 'issues'])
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
