"""Unit tests for Gemini LLM provider and AC command planner."""

from __future__ import annotations

import json
import os
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

import httpx

from ac_controller import ACCommandPlan, ACPlanner, ACState, GeminiProvider, LLMError
from ac_controller.cli import build_parser
from ac_controller.planner import COMMAND_PLAN_SCHEMA, build_user_prompt, sanitize_state_for_prompt


def _gemini_response_payload(inner_obj: dict) -> dict:
    return {
        "candidates": [
            {
                "content": {
                    "role": "model",
                    "parts": [{"text": json.dumps(inner_obj)}],
                },
                "finishReason": "STOP",
            }
        ]
    }


class GeminiProviderTests(unittest.TestCase):
    def test_generate_json_success(self) -> None:
        captured: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured["url"] = str(request.url)
            captured["headers"] = dict(request.headers)
            captured["body"] = json.loads(request.content.decode("utf-8"))
            return httpx.Response(
                200,
                json=_gemini_response_payload(
                    {"status": "ok", "summary": "Off in 30m", "commands": []}
                ),
            )

        client = httpx.Client(transport=httpx.MockTransport(handler))
        provider = GeminiProvider(
            api_key="test-gemini-key",
            model="gemini-3.8-flash",
            http_client=client,
        )
        res = provider.generate_json(
            system_prompt="sys",
            user_prompt="usr",
            response_schema=COMMAND_PLAN_SCHEMA,
        )

        self.assertEqual(res["status"], "ok")
        self.assertEqual(
            captured["url"],
            "https://generativelanguage.googleapis.com/v1beta/models/gemini-3.8-flash:generateContent",
        )
        self.assertEqual(captured["headers"]["x-goog-api-key"], "test-gemini-key")
        self.assertEqual(captured["body"]["systemInstruction"]["parts"][0]["text"], "sys")
        self.assertEqual(captured["body"]["contents"][0]["parts"][0]["text"], "usr")
        self.assertEqual(
            captured["body"]["generationConfig"]["responseMimeType"],
            "application/json",
        )
        self.assertEqual(
            captured["body"]["generationConfig"]["responseSchema"],
            COMMAND_PLAN_SCHEMA,
        )

    def test_missing_api_key_raises(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            provider = GeminiProvider(api_key="")
            with self.assertRaises(LLMError):
                provider.generate_json(
                    system_prompt="s",
                    user_prompt="u",
                    response_schema=COMMAND_PLAN_SCHEMA,
                )

    def test_429_fails_over_immediately_to_fallback_model(self) -> None:
        urls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            urls.append(str(request.url))
            if "gemini-3.8-flash" in str(request.url):
                return httpx.Response(429, headers={"Retry-After": "60"}, text="rate limited")
            return httpx.Response(
                200,
                json=_gemini_response_payload({"status": "ok", "summary": "done", "commands": []}),
            )

        client = httpx.Client(transport=httpx.MockTransport(handler))
        provider = GeminiProvider(
            api_key="test-key",
            model="gemini-3.8-flash",
            fallback_models=("gemini-3.6-flash",),
            http_client=client,
        )
        with self.assertLogs("ac_controller.llm", level="WARNING") as logs:
            res = provider.generate_json(
                system_prompt="s",
                user_prompt="u",
                response_schema=COMMAND_PLAN_SCHEMA,
            )
        self.assertEqual(len(urls), 2)
        self.assertTrue(urls[0].endswith("/gemini-3.8-flash:generateContent"))
        self.assertTrue(urls[1].endswith("/gemini-3.6-flash:generateContent"))
        self.assertEqual(res["summary"], "done")
        self.assertIn("failing over", "\n".join(logs.output))

    def test_non_retryable_400_fails_immediately_without_failover(self) -> None:
        calls = 0

        def handler(_request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            return httpx.Response(400, text="bad schema HTTP 429 mentioned in error")

        client = httpx.Client(transport=httpx.MockTransport(handler))
        provider = GeminiProvider(
            api_key="test-key",
            model="gemini-3.8-flash",
            fallback_models=("gemini-3.6-flash",),
            http_client=client,
        )
        with self.assertLogs("ac_controller.llm", level="ERROR"):
            with self.assertRaises(LLMError):
                provider.generate_json(
                    system_prompt="s",
                    user_prompt="u",
                    response_schema=COMMAND_PLAN_SCHEMA,
                )
        self.assertEqual(calls, 1)

    def test_all_models_exhausted_logs_error_and_raises(self) -> None:
        calls = 0

        def handler(_request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            return httpx.Response(503, text="overloaded")

        provider = GeminiProvider(
            api_key="test-key",
            model="gemini-3.8-flash",
            fallback_models=("gemini-3.6-flash",),
            http_client=httpx.Client(transport=httpx.MockTransport(handler)),
        )
        with self.assertLogs("ac_controller.llm", level="ERROR") as logs:
            with self.assertRaises(LLMError):
                provider.generate_json(system_prompt="s", user_prompt="u", response_schema={})
        self.assertEqual(calls, 2)
        self.assertIn("All Gemini models", "\n".join(logs.output))

    def test_blocked_or_invalid_json_raises(self) -> None:
        def blocked_handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"promptFeedback": {"blockReason": "SAFETY"}})

        provider = GeminiProvider(
            api_key="test-key",
            http_client=httpx.Client(transport=httpx.MockTransport(blocked_handler)),
        )
        with self.assertRaises(LLMError):
            provider.generate_json(system_prompt="s", user_prompt="u", response_schema={})

        def bad_json_handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={"candidates": [{"content": {"parts": [{"text": "{not json"}]}, "finishReason": "STOP"}]},
            )

        provider2 = GeminiProvider(
            api_key="test-key",
            http_client=httpx.Client(transport=httpx.MockTransport(bad_json_handler)),
        )
        with self.assertRaises(LLMError):
            provider2.generate_json(system_prompt="s", user_prompt="u", response_schema={})

    def test_503_falls_back_to_secondary_model_and_skips_thought_parts(self) -> None:
        urls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            urls.append(str(request.url))
            if "gemini-3.8-flash" in str(request.url):
                return httpx.Response(503, text="high demand")
            return httpx.Response(
                200,
                json={
                    "candidates": [
                        {
                            "content": {
                                "role": "model",
                                "parts": [
                                    {"text": "internal thought", "thought": True},
                                    {"text": json.dumps({"status": "ok", "summary": "fallback ok", "commands": []})},
                                ],
                            },
                            "finishReason": "STOP",
                        }
                    ]
                },
            )

        provider = GeminiProvider(
            api_key="test-key",
            model="gemini-3.8-flash",
            fallback_models=("gemini-3.6-flash",),
            http_client=httpx.Client(transport=httpx.MockTransport(handler)),
        )
        res = provider.generate_json(
            system_prompt="s",
            user_prompt="u",
            response_schema=COMMAND_PLAN_SCHEMA,
        )
        self.assertEqual(res["summary"], "fallback ok")
        self.assertEqual(len(urls), 2)
        self.assertTrue(urls[0].endswith("/gemini-3.8-flash:generateContent"))
        self.assertTrue(urls[1].endswith("/gemini-3.6-flash:generateContent"))


class PlannerTests(unittest.TestCase):
    def test_prompt_excludes_sensitive_data_and_formats_local_time(self) -> None:
        state = ACState(
            online=True,
            power=True,
            temp_set=25,
            temp_current=28,
            mode="cold",
            fan_speed="2",
            digit_light=False,
            power_consumption_kwh=42.5,
            raw_properties={"device_id": "SECRET_DEV_ID", "local_key": "SECRET_KEY"},
        )
        safe = sanitize_state_for_prompt(state)
        self.assertEqual(
            safe,
            {
                "power": True,
                "temp_set": 25,
                "temp_current": 28,
                "mode": "cold",
                "windspeed": "2",
                "digit_light": False,
            },
        )
        utc_now = datetime(2026, 12, 5, 18, 0, 0, tzinfo=timezone.utc)
        prompt = build_user_prompt("turn off in 30 mins", now=utc_now, tz_name="Asia/Kolkata", state=state)
        self.assertNotIn("SECRET_DEV_ID", prompt)
        self.assertNotIn("SECRET_KEY", prompt)
        parsed = json.loads(prompt)
        self.assertEqual(parsed["now"], "2026-12-05T23:30:00+05:30")
        self.assertEqual(parsed["timezone"], "Asia/Kolkata")
        self.assertEqual(parsed["request"], "turn off in 30 mins")
        self.assertIn("ac_state", parsed)

    def test_empty_prompt_rejected(self) -> None:
        with self.assertRaises(ValueError):
            build_user_prompt("   ")

    def test_planner_parses_multi_phase_gemini_output(self) -> None:
        fake_response = {
            "status": "ok",
            "summary": "Turn off in 30 min (00:00), wake at 03:00 for 1h.",
            "commands": [
                {
                    "phase": 1,
                    "delay_s": 0,
                    "note": "Arm 30m off-timer",
                    "params": {"count_off": 30},
                },
                {
                    "phase": 2,
                    "delay_s": 1875,
                    "note": "Blank standby LED before arming wake",
                    "params": {"digit_light": False},
                },
                {
                    "phase": 3,
                    "delay_s": 2,
                    "note": "Arm wake for 03:00",
                    "params": {"count_on": 179},
                },
            ],
        }

        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json=_gemini_response_payload(fake_response))

        provider = GeminiProvider(
            api_key="test-key",
            http_client=httpx.Client(transport=httpx.MockTransport(handler)),
        )
        planner = ACPlanner(provider=provider, tz_name="Asia/Kolkata")
        plan = planner.plan(
            "turn off in 30 mins and turn on at 3 am for an hour",
            now=datetime(2026, 12, 5, 23, 30, 0),
        )

        self.assertIsInstance(plan, ACCommandPlan)
        self.assertEqual(plan.status, "ok")
        self.assertEqual(len(plan.commands), 3)
        self.assertEqual(plan.commands[0].delay_s, 0)
        self.assertEqual(plan.commands[0].params, {"count_off": 30})
        self.assertEqual(plan.commands[1].delay_s, 1875)
        self.assertEqual(plan.commands[2].params, {"count_on": 179})

        item_props = COMMAND_PLAN_SCHEMA["properties"]["commands"]["items"]["properties"]
        self.assertIn("delay_s", item_props)
        self.assertNotIn("action", item_props)
        self.assertNotIn("immediate", item_props)
        self.assertNotIn("execute_at", item_props)
        self.assertIn("Power", item_props["params"]["properties"])
        self.assertIn("step", item_props["params"]["properties"])

    def test_planner_rejects_malformed_plan(self) -> None:
        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json=_gemini_response_payload({"status": "ok"}))

        provider = GeminiProvider(
            api_key="test-key",
            http_client=httpx.Client(transport=httpx.MockTransport(handler)),
        )
        with self.assertRaises(LLMError):
            ACPlanner(provider=provider).plan("turn on")

        bad_delay_cmd = {
            "status": "ok",
            "summary": "bad",
            "commands": [{"phase": 1, "delay_s": True, "params": {"Power": True}}],
        }
        provider2 = GeminiProvider(
            api_key="test-key",
            http_client=httpx.Client(
                transport=httpx.MockTransport(
                    lambda _r: httpx.Response(200, json=_gemini_response_payload(bad_delay_cmd))
                )
            ),
        )
        with self.assertRaises(LLMError):
            ACPlanner(provider=provider2).plan("turn on")

    def test_cli_plan_subcommand_parsing(self) -> None:
        parser = build_parser()
        args = parser.parse_args(["plan", "turn off in 30 mins", "--with-state", "--json"])
        self.assertEqual(args.command, "plan")
        self.assertEqual(args.prompt, "turn off in 30 mins")
        self.assertTrue(args.with_state)
        self.assertTrue(args.json)


if __name__ == "__main__":
    unittest.main()
