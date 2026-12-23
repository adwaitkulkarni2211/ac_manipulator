"""Unit tests for TelegramBotClient and outbound secret sanitizer."""

from __future__ import annotations

import json
import os
import unittest
from unittest.mock import patch

import httpx

from ac_controller.telegram.client import TelegramBotClient, TelegramError
from ac_controller.telegram.sanitizer import redact_bot_token, sanitize_outbound_text


class TelegramTests(unittest.TestCase):
    def test_sanitize_outbound_text_scrubs_secrets_urls_and_tracebacks(self) -> None:
        token = "123456789:AAHfakeBotTokenValue123456789"
        tuya_secret = "super-tuya-secret-xyz"
        device_id = "bf1234567890device"
        gemini_key = "AIzaSyFakeGeminiKeyValue1234567890"
        raw = (
            f"POST https://api.telegram.org/bot{token}/sendMessage failed\n"
            f"Authorization: Bearer ya29.some-secret-token\n"
            f"device={device_id} tuya={tuya_secret} gemini={gemini_key}\n"
            "Traceback (most recent call last):\n"
            '  File "C:\\secret\\app.py", line 42, in run\n'
            "    raise RuntimeError('boom')\n"
            "RuntimeError: boom\n\n"
            "User-visible context."
        )
        with patch.dict(
            os.environ,
            {
                "TELEGRAM_BOT_TOKEN": token,
                "TUYA_ACCESS_SECRET": tuya_secret,
                "TUYA_DEVICE_ID": device_id,
                "GEMINI_API_KEY": gemini_key,
            },
            clear=False,
        ):
            cleaned = sanitize_outbound_text(raw, secrets=("extra-secret-val",))

        for leaked in (token, tuya_secret, device_id, gemini_key, "ya29.some-secret-token", "app.py"):
            self.assertNotIn(leaked, cleaned)
        self.assertIn("[REDACTED]", cleaned)
        self.assertIn("[traceback omitted]", cleaned)
        self.assertIn("User-visible context.", cleaned)

    def test_sanitize_truncates_long_messages(self) -> None:
        cleaned = sanitize_outbound_text("a" * 50, max_length=20)
        self.assertEqual(len(cleaned), 20)
        self.assertTrue(cleaned.endswith("..."))

    def test_redact_bot_token_handles_urls_and_raw_tokens(self) -> None:
        token = "987654321:ZZZfakeTokenValue1234567890"
        text = f"https://api.telegram.org/bot{token}/getUpdates failed ({token})"
        redacted = redact_bot_token(text, token)
        self.assertNotIn(token, redacted)
        self.assertIn("/bot[REDACTED]/getUpdates", redacted)

    def test_client_send_message_get_updates_and_delete_webhook(self) -> None:
        seen: list[tuple[str, dict]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            seen.append((str(request.url), body))
            if str(request.url).endswith("/sendMessage"):
                return httpx.Response(200, json={"ok": True, "result": {"message_id": 7}})
            if str(request.url).endswith("/getUpdates"):
                return httpx.Response(200, json={"ok": True, "result": [{"update_id": 10}]})
            if str(request.url).endswith("/deleteWebhook"):
                return httpx.Response(200, json={"ok": True, "result": True})
            return httpx.Response(404)

        client = TelegramBotClient(
            "111222333:AAHtestTokenValue123456789",
            http_client=httpx.Client(transport=httpx.MockTransport(handler)),
        )
        with self.assertLogs("ac_controller.telegram.client", level="INFO") as logs:
            res = client.send_message(42, "hello")
            updates = client.get_updates(offset=10, timeout=2)
            deleted = client.delete_webhook(drop_pending_updates=True)

        self.assertEqual(res["result"]["message_id"], 7)
        self.assertEqual(updates, [{"update_id": 10}])
        self.assertTrue(deleted["ok"])
        self.assertEqual(seen[0][1], {"chat_id": 42, "text": "hello"})
        self.assertEqual(seen[1][1], {"timeout": 2, "offset": 10})
        self.assertEqual(seen[2][1], {"drop_pending_updates": True})
        self.assertNotIn("AAHtestTokenValue", "\n".join(logs.output))

    def test_client_redacts_token_on_http_error_and_warns_on_409(self) -> None:
        token = "111222333:AAHsecretTokenValue123456789"

        def fail_handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError(f"failed for https://api.telegram.org/bot{token}/sendMessage")

        client = TelegramBotClient(
            token,
            http_client=httpx.Client(transport=httpx.MockTransport(fail_handler)),
        )
        with self.assertLogs("ac_controller.telegram.client", level="ERROR") as logs:
            with self.assertRaises(TelegramError) as ctx:
                client.send_message(1, "hi")
        self.assertNotIn(token, str(ctx.exception))
        self.assertNotIn(token, "\n".join(logs.output))
        self.assertIn("[REDACTED]", str(ctx.exception))

        def conflict_handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(409, json={"ok": False, "error_code": 409, "description": "Conflict: webhook active"})

        client409 = TelegramBotClient(
            token,
            http_client=httpx.Client(transport=httpx.MockTransport(conflict_handler)),
        )
        with self.assertLogs("ac_controller.telegram.client", level="ERROR") as logs409:
            with self.assertRaises(TelegramError):
                client409.get_updates(timeout=1)
        self.assertIn("--delete-webhook", "\n".join(logs409.output))

    def test_client_set_webhook_validates_and_redacts_secrets(self) -> None:
        token = "111222333:AAHsetWebhookTokenValue12345"
        secret = "super-webhook-secret-xyz"
        captured: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            self.assertTrue(str(request.url).endswith("/setWebhook"))
            captured.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, json={"ok": True, "result": True})

        client = TelegramBotClient(
            token,
            http_client=httpx.Client(transport=httpx.MockTransport(handler)),
        )
        with self.assertLogs("ac_controller.telegram.client", level="INFO") as logs:
            res = client.set_webhook(
                "https://ac.run.app/webhook/telegram",
                secret_token=secret,
                drop_pending_updates=True,
            )
        self.assertTrue(res["ok"])
        self.assertEqual(
            captured[0],
            {
                "url": "https://ac.run.app/webhook/telegram",
                "secret_token": secret,
                "allowed_updates": ["message", "edited_message"],
                "drop_pending_updates": True,
            },
        )
        joined = "\n".join(logs.output)
        self.assertIn("https://ac.run.app/webhook/telegram", joined)
        self.assertNotIn(secret, joined)
        self.assertNotIn(token, joined)

        with self.assertLogs("ac_controller.telegram.client", level="ERROR"):
            with self.assertRaises(TelegramError):
                client.set_webhook("http://insecure.example.com/webhook", secret_token=secret)

        with self.assertLogs("ac_controller.telegram.client", level="ERROR"):
            with self.assertRaises(TelegramError):
                client.set_webhook("https://ac.run.app/webhook/telegram", secret_token="   ")
        self.assertEqual(len(captured), 1)

        def fail_handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(400, json={"ok": False, "error_code": 400, "description": f"bad {secret}"})

        client_fail = TelegramBotClient(
            token,
            http_client=httpx.Client(transport=httpx.MockTransport(fail_handler)),
        )
        with self.assertLogs("ac_controller.telegram.client", level="ERROR"):
            with self.assertRaises(TelegramError) as ctx:
                client_fail.set_webhook("https://ac.run.app/webhook/telegram", secret_token=secret)
        self.assertNotIn(secret, str(ctx.exception))
        self.assertNotIn(token, str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
