import io
import json
import os
import unittest
from http.client import IncompleteRead
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from briefing.services import DeliveryUncertain, Http, ServiceError, Telegram


def rejected(seconds):
    return {"ok": False, "error_code": 429, "parameters": {"retry_after": seconds},
            "description": "PRIVATE_DESC"}


class TelegramTransportTests(unittest.TestCase):
    def setUp(self):
        self.http = Http()
        with patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "PRIVATE_TOKEN"}):
            self.bot = Telegram(self.http)
        self.sleep = self.enterContext(patch("briefing.services.time.sleep"))
        self.log = self.enterContext(patch("sys.stdout", new_callable=io.StringIO))
        self.success = {"ok": True, "result": {"message_id": 12}}

    def test_http_429_waits_and_repeats_identical_request(self):
        stream = io.BytesIO(json.dumps(rejected(3)).encode())
        response = Mock()
        response.read.return_value = json.dumps(self.success).encode()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        self.http.opener.open = Mock(side_effect=[
            HTTPError("https://api.telegram.org/botPRIVATE_TOKEN/sendMessage", 429, "", {}, stream), response])
        self.assertEqual(self.bot.send("123", "PRIVATE_TEXT"), self.success["result"])
        self.assertTrue(stream.closed)
        self.sleep.assert_called_once_with(3)
        first, second = self.http.opener.open.call_args_list
        self.assertEqual(first.args[0].data, second.args[0].data)
        self.assertNotIn("PRIVATE", self.log.getvalue())

    def test_untrusted_delay_and_repeated_429_do_not_loop(self):
        for delay in (None, 0, -1, 31, True, "1", 1.5, [], {}):
            with self.subTest(delay=delay):
                self.http.json = Mock(return_value=rejected(delay))
                with self.assertRaisesRegex(ServiceError, "HTTP 429") as error:
                    self.bot.send("123", "PRIVATE_TEXT")
                self.assertNotIsInstance(error.exception, DeliveryUncertain)
                self.http.json.assert_called_once()
                self.sleep.assert_not_called()
        self.http.json = Mock(return_value=rejected(30))
        with self.assertRaisesRegex(ServiceError, "HTTP 429") as error:
            self.bot.send("123", "PRIVATE_TEXT")
        self.assertEqual(self.http.json.call_count, 2)
        self.sleep.assert_called_once_with(30)
        self.assertNotIn("PRIVATE", self.log.getvalue() + str(error.exception))

    def test_ambiguous_delivery_is_never_repeated(self):
        for failure in (ServiceError("HTTP 503"), ServiceError("HTTP 408"),
                        ServiceError("JSON 응답 해석 실패"), {"ok": True}, None, []):
            with self.subTest(failure=failure):
                self.http.json = Mock(side_effect=[failure, self.success])
                with self.assertRaises(DeliveryUncertain):
                    self.bot.send("123", "hello")
                self.http.json.assert_called_once()
                self.sleep.assert_not_called()

    def test_partial_response_keeps_checkpoint_pending(self):
        self.http.opener.open = Mock(side_effect=IncompleteRead(b"PRIVATE"))
        with self.assertRaises(DeliveryUncertain) as error:
            self.bot.send("123", "hello")
        self.http.opener.open.assert_called_once()
        self.assertNotIn("PRIVATE", str(error.exception))

    def test_transient_read_failure_is_retried_once(self):
        for method in ("getMe", "getChat", "getUpdates"):
            with self.subTest(method=method):
                self.http.json = Mock(side_effect=[ServiceError("HTTP 502"), self.success])
                self.assertEqual(self.bot.call(method, {}), self.success["result"])
                self.assertEqual(self.http.json.call_count, 2)

    def test_read_timeout_exhaustion_is_bounded(self):
        self.http.opener.open = Mock(side_effect=TimeoutError())
        with self.assertRaisesRegex(ServiceError, "시간 초과"):
            self.bot.call("getChat", {})
        self.assertEqual(self.http.opener.open.call_count, 2)

    def test_permanent_errors_and_acknowledging_updates_are_not_retried(self):
        for method, payload, code in (("getMe", {}, 401), ("getChat", {}, 403),
                                      ("getUpdates", {"offset": 2}, 503), ("sendMessage", {}, 400)):
            with self.subTest(method=method):
                self.http.json = Mock(return_value={"ok": False, "error_code": code, "description": "PRIVATE"})
                with self.assertRaisesRegex(ServiceError, f"HTTP {code}") as error:
                    self.bot.call(method, payload)
                self.assertNotIsInstance(error.exception, DeliveryUncertain)
                self.http.json.assert_called_once()
                self.sleep.assert_not_called()
                self.assertNotIn("PRIVATE", str(error.exception))
