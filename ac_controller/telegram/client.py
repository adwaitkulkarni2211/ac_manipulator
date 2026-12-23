"""Lightweight httpx-based Telegram Bot API client."""

from __future__ import annotations

import logging
from typing import Any, Protocol

import httpx

from ac_controller.config import get_secret

from .sanitizer import redact_bot_token

logger = logging.getLogger(__name__)

DEFAULT_TELEGRAM_API_BASE = "https://api.telegram.org"


class TelegramError(RuntimeError):
    """Raised when a Telegram Bot API request fails or is misconfigured."""


class TelegramMessenger(Protocol):
    """Minimal outbound messaging interface for dependency inversion and testing."""

    def send_message(self, chat_id: int | str, text: str) -> dict[str, Any]:
        """Send a plain-text message to `chat_id`."""
        ...


class TelegramBotClient:
    """Direct httpx client for Telegram Bot API (`sendMessage`, `getUpdates`, `deleteWebhook`)."""

    def __init__(
        self,
        bot_token: str | None = None,
        *,
        base_url: str = DEFAULT_TELEGRAM_API_BASE,
        timeout_s: float = 10.0,
        http_client: httpx.Client | None = None,
    ) -> None:
        resolved = bot_token if bot_token is not None else get_secret("TELEGRAM_BOT_TOKEN")
        self.bot_token = resolved.strip()
        if not self.bot_token:
            raise TelegramError("TELEGRAM_BOT_TOKEN is required.")
        self.base_url = base_url.rstrip("/")
        self.timeout_s = max(1.0, float(timeout_s))
        self._http_client = http_client

    def _endpoint(self, method: str) -> str:
        return f"{self.base_url}/bot{self.bot_token}/{method}"

    def _post(
        self,
        method: str,
        payload: dict[str, Any],
        *,
        timeout_s: float | None = None,
    ) -> dict[str, Any]:
        url = self._endpoint(method)
        req_timeout = self.timeout_s if timeout_s is None else max(1.0, float(timeout_s))
        try:
            if self._http_client is not None:
                resp = self._http_client.post(url, json=payload, timeout=req_timeout)
            else:
                with httpx.Client(timeout=req_timeout) as client:
                    resp = client.post(url, json=payload)
        except httpx.HTTPError as exc:
            safe_err = redact_bot_token(str(exc), self.bot_token)
            logger.error("Telegram %s HTTP request failed: %s", method, safe_err)
            raise TelegramError(f"Telegram {method} request failed: {safe_err}") from None

        safe_body = redact_bot_token(resp.text[:300], self.bot_token)
        if resp.status_code >= 400:
            if method == "getUpdates" and resp.status_code == 409:
                logger.error(
                    "Telegram getUpdates returned HTTP 409: a webhook is currently active. "
                    "Re-run local-bot with --delete-webhook to switch to polling."
                )
            else:
                logger.error(
                    "Telegram %s returned HTTP %d: %s",
                    method,
                    resp.status_code,
                    safe_body,
                )
            raise TelegramError(f"Telegram {method} failed (HTTP {resp.status_code}): {safe_body}")

        try:
            data = resp.json()
        except ValueError as exc:
            logger.error("Telegram %s returned non-JSON response: %s", method, safe_body)
            raise TelegramError(f"Telegram {method} returned invalid JSON.") from exc

        if not isinstance(data, dict) or not data.get("ok"):
            err_code = data.get("error_code") if isinstance(data, dict) else None
            err_desc = redact_bot_token(
                str(data.get("description", safe_body) if isinstance(data, dict) else safe_body),
                self.bot_token,
            )
            if method == "getUpdates" and err_code == 409:
                logger.error(
                    "Telegram getUpdates conflict (409): a webhook is active. "
                    "Re-run local-bot with --delete-webhook to switch to polling."
                )
            else:
                logger.error("Telegram %s API error (code=%s): %s", method, err_code, err_desc)
            raise TelegramError(f"Telegram {method} API error ({err_code}): {err_desc}")

        return data

    def send_message(self, chat_id: int | str, text: str) -> dict[str, Any]:
        """Send a plain-text Telegram message with token redaction defense-in-depth."""
        safe_text = redact_bot_token(str(text), self.bot_token)
        data = self._post("sendMessage", {"chat_id": chat_id, "text": safe_text})
        logger.info("Sent Telegram message: chat_id=%s chars=%d", chat_id, len(safe_text))
        return data

    def get_updates(
        self,
        *,
        offset: int | None = None,
        timeout: int = 2,
    ) -> list[dict[str, Any]]:
        """Long-poll Telegram updates for local developer mode."""
        poll_timeout = max(0, int(timeout))
        payload: dict[str, Any] = {"timeout": poll_timeout}
        if offset is not None:
            payload["offset"] = int(offset)
        data = self._post(
            "getUpdates",
            payload,
            timeout_s=max(self.timeout_s, poll_timeout + 5.0),
        )
        result = data.get("result", [])
        if not isinstance(result, list):
            logger.warning("Telegram getUpdates returned unexpected result type: %s", type(result).__name__)
            return []
        return result

    def delete_webhook(self, *, drop_pending_updates: bool = False) -> dict[str, Any]:
        """Delete an active webhook (explicit opt-in for local polling)."""
        data = self._post("deleteWebhook", {"drop_pending_updates": bool(drop_pending_updates)})
        logger.info("Deleted Telegram webhook (drop_pending_updates=%s).", drop_pending_updates)
        return data

    def set_webhook(
        self,
        url: str,
        *,
        secret_token: str | None = None,
        drop_pending_updates: bool = False,
    ) -> dict[str, Any]:
        """Register an HTTPS webhook URL with Telegram using X-Telegram-Bot-Api-Secret-Token."""
        cleaned_url = str(url or "").strip()
        if not cleaned_url.startswith("https://") or len(cleaned_url) <= len("https://"):
            logger.error("Rejected Telegram setWebhook call: URL must start with https://.")
            raise TelegramError("Telegram webhook URL must be a valid https:// URL.")

        resolved_secret = (
            secret_token if secret_token is not None else get_secret("TELEGRAM_WEBHOOK_SECRET")
        )
        cleaned_secret = str(resolved_secret or "").strip()
        if not cleaned_secret:
            logger.error("Rejected Telegram setWebhook call: TELEGRAM_WEBHOOK_SECRET is required.")
            raise TelegramError("TELEGRAM_WEBHOOK_SECRET is required to register a webhook.")

        payload: dict[str, Any] = {
            "url": cleaned_url,
            "secret_token": cleaned_secret,
            "allowed_updates": ["message", "edited_message"],
            "drop_pending_updates": bool(drop_pending_updates),
        }
        try:
            data = self._post("setWebhook", payload)
        except TelegramError as exc:
            safe_msg = str(exc).replace(cleaned_secret, "[REDACTED]")
            raise TelegramError(safe_msg) from None
        logger.info(
            "Registered Telegram webhook: url=%s drop_pending_updates=%s",
            cleaned_url,
            bool(drop_pending_updates),
        )
        return data


__all__ = [
    "DEFAULT_TELEGRAM_API_BASE",
    "TelegramBotClient",
    "TelegramError",
    "TelegramMessenger",
]
