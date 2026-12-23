"""Unit tests for shared GCP OAuth token acquisition (ac_controller.gcp_auth)."""

from __future__ import annotations

import unittest
from unittest.mock import MagicMock, patch

import httpx

from ac_controller.config import ConfigError, _get_gcp_access_token
from ac_controller.gcp_auth import GCPAuthError, METADATA_TOKEN_URL, get_gcp_access_token


class GCPAuthTests(unittest.TestCase):
    def test_prefers_google_auth_adc_and_redacts_token(self) -> None:
        secret_tok = "ya29.super-secret-adc-token"
        mock_creds = MagicMock()
        mock_creds.token = secret_tok

        with (
            patch("google.auth.default", return_value=(mock_creds, "my-proj")) as mock_default,
            patch("google.auth.transport.requests.Request"),
            self.assertLogs("ac_controller.gcp_auth", level="INFO") as logs,
        ):
            tok = get_gcp_access_token()

        self.assertEqual(tok, secret_tok)
        mock_default.assert_called_once()
        mock_creds.refresh.assert_called_once()
        self.assertNotIn(secret_tok, "\n".join(logs.output))

    def test_falls_back_to_metadata_server_when_adc_fails(self) -> None:
        secret_tok = "ya29.metadata-secret-token"

        def handler(request: httpx.Request) -> httpx.Response:
            self.assertEqual(str(request.url), METADATA_TOKEN_URL)
            self.assertEqual(request.headers.get("Metadata-Flavor"), "Google")
            return httpx.Response(200, json={"access_token": secret_tok})

        client = httpx.Client(transport=httpx.MockTransport(handler))
        with (
            patch("google.auth.default", side_effect=OSError("no adc")),
            self.assertLogs("ac_controller.gcp_auth", level="INFO") as logs,
        ):
            tok = get_gcp_access_token(http_client=client)

        self.assertEqual(tok, secret_tok)
        joined = "\n".join(logs.output)
        self.assertIn("Metadata Server", joined)
        self.assertNotIn(secret_tok, joined)

    def test_metadata_server_errors_raise_gcp_auth_error(self) -> None:
        def error_status(request: httpx.Request) -> httpx.Response:
            return httpx.Response(503, text="unavailable")

        client_503 = httpx.Client(transport=httpx.MockTransport(error_status))
        with (
            patch("google.auth.default", side_effect=OSError("no adc")),
            self.assertLogs("ac_controller.gcp_auth", level="ERROR"),
        ):
            with self.assertRaises(GCPAuthError) as ctx:
                get_gcp_access_token(http_client=client_503)
        self.assertIn("503", str(ctx.exception))

        def missing_token(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={})

        client_empty = httpx.Client(transport=httpx.MockTransport(missing_token))
        with (
            patch("google.auth.default", side_effect=OSError("no adc")),
            self.assertLogs("ac_controller.gcp_auth", level="ERROR"),
        ):
            with self.assertRaises(GCPAuthError):
                get_gcp_access_token(http_client=client_empty)

        def network_fail(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("refused")

        client_net = httpx.Client(transport=httpx.MockTransport(network_fail))
        with (
            patch("google.auth.default", side_effect=OSError("no adc")),
            self.assertLogs("ac_controller.gcp_auth", level="ERROR"),
        ):
            with self.assertRaises(GCPAuthError):
                get_gcp_access_token(http_client=client_net)

    def test_config_wrapper_translates_gcp_auth_error_to_config_error(self) -> None:
        with patch("ac_controller.config.get_gcp_access_token", side_effect=GCPAuthError("boom")):
            with self.assertRaises(ConfigError) as ctx:
                _get_gcp_access_token()
        self.assertIn("boom", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
