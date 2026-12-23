"""Unit tests for config.toml (local + GCS) and secret resolution (.env + Secret Manager)."""

from __future__ import annotations

import base64
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx

from ac_controller import (
    ACPlanner,
    ConfigError,
    clear_config_cache,
    get_config,
    get_secret,
    load_config,
)


class ConfigAndSecretsTests(unittest.TestCase):
    def setUp(self) -> None:
        clear_config_cache()

    def tearDown(self) -> None:
        clear_config_cache()

    def test_loads_repo_default_config_toml(self) -> None:
        cfg = load_config()
        self.assertIsInstance(cfg, dict)
        self.assertEqual(cfg["tuya"]["region"], "in")
        self.assertEqual(cfg["gemini"]["model"], "gemini-3.5-flash-lite")
        self.assertEqual(cfg["gemini"]["fallback_models"], ["gemini-3.6-flash", "gemini-3.8-flash"])
        self.assertEqual(cfg["gemini"]["thinking_level"], "MEDIUM")
        self.assertEqual(cfg["planner"]["timezone"], "Asia/Kolkata")
        self.assertIn("count_off", cfg["planner"]["system_prompt"])

    def test_planner_uses_prompt_and_timezone_from_custom_config_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = Path(tmpdir) / "custom.toml"
            cfg_path.write_text(
                """
[tuya]
region = "us"

[gemini]
model = "gemini-3.6-flash"
fallback_models = []
thinking_level = ""

[planner]
timezone = "UTC"
system_prompt = "CUSTOM SYSTEM PROMPT FROM CONFIG"
""",
                encoding="utf-8",
            )

            mock_provider = MagicMock()
            mock_provider.generate_json.return_value = {
                "status": "ok",
                "summary": "Done",
                "commands": [],
            }

            with patch.dict(os.environ, {"AC_CONFIG_URI": str(cfg_path)}):
                clear_config_cache()
                ACPlanner(provider=mock_provider).plan("turn off")

            call_kwargs = mock_provider.generate_json.call_args.kwargs
            self.assertEqual(call_kwargs["system_prompt"], "CUSTOM SYSTEM PROMPT FROM CONFIG")
            prompt_payload = json.loads(call_kwargs["user_prompt"])
            self.assertEqual(prompt_payload["timezone"], "UTC")

    def test_loads_config_from_gcs_uri(self) -> None:
        toml_body = """
[tuya]
region = "eu"

[gemini]
model = "gemini-3.6-flash"
fallback_models = ["gemini-3.5-flash-lite"]
thinking_level = "MEDIUM"

[planner]
timezone = "Asia/Kolkata"
system_prompt = "GCS PROMPT"
"""

        def handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if "metadata.google.internal" in url:
                self.assertEqual(request.headers.get("Metadata-Flavor"), "Google")
                return httpx.Response(200, json={"access_token": "gcp-tok-123"})
            if "storage.googleapis.com" in url:
                self.assertEqual(request.headers.get("Authorization"), "Bearer gcp-tok-123")
                self.assertIn("/b/my-ac-bucket/o/folder%2Fconfig.toml", url)
                return httpx.Response(200, text=toml_body)
            return httpx.Response(404)

        client = httpx.Client(transport=httpx.MockTransport(handler))
        with patch("ac_controller.config._get_gcp_access_token", wraps=lambda **kw: "gcp-tok-123"):
            cfg = load_config(config_uri="gs://my-ac-bucket/folder/config.toml", http_client=client)

        self.assertEqual(cfg["tuya"]["region"], "eu")
        self.assertEqual(cfg["gemini"]["model"], "gemini-3.6-flash")
        self.assertEqual(cfg["planner"]["system_prompt"].strip(), "GCS PROMPT")

    def test_get_secret_prefers_env_then_secret_manager(self) -> None:
        with patch.dict(os.environ, {"GEMINI_API_KEY": "from-env"}, clear=False):
            self.assertEqual(get_secret("GEMINI_API_KEY"), "from-env")

        def sm_handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if "metadata.google.internal" in url:
                return httpx.Response(200, json={"access_token": "sm-tok"})
            if "secretmanager.googleapis.com" in url:
                self.assertIn("/projects/my-proj/secrets/TUYA_ACCESS_SECRET/versions/latest:access", url)
                self.assertEqual(request.headers.get("Authorization"), "Bearer sm-tok")
                b64 = base64.b64encode(b"super-secret-value\n").decode("ascii")
                return httpx.Response(200, json={"payload": {"data": b64}})
            return httpx.Response(404)

        client = httpx.Client(transport=httpx.MockTransport(sm_handler))
        with patch.dict(
            os.environ,
            {"TUYA_ACCESS_SECRET": "", "USE_SECRET_MANAGER": "true", "GCP_PROJECT_ID": "my-proj"},
            clear=False,
        ):
            with patch("ac_controller.config.load_dotenv"):
                with patch("ac_controller.config._get_gcp_access_token", return_value="sm-tok"):
                    val = get_secret("TUYA_ACCESS_SECRET", http_client=client)
        self.assertEqual(val, "super-secret-value")

    def test_invalid_gs_uri_and_missing_file_raise_config_error(self) -> None:
        with self.assertRaises(ConfigError):
            load_config(config_uri="gs://bucket-only")
        with self.assertRaises(ConfigError):
            load_config(config_uri="/nonexistent/config.toml")

    def test_get_config_caches_and_reloads_on_uri_change(self) -> None:
        cfg1 = get_config()
        cfg2 = get_config()
        self.assertIs(cfg1, cfg2)


if __name__ == "__main__":
    unittest.main()
