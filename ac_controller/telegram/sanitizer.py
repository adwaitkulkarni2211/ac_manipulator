"""Outbound secret, token, device-ID, and traceback scrubbing helpers."""

from __future__ import annotations

import os
import re
from collections.abc import Iterable
from typing import Any

DEFAULT_MAX_MESSAGE_LENGTH = 4000
_REDACTED = "[REDACTED]"

DEFAULT_SECRET_ENV_NAMES: tuple[str, ...] = (
    "TELEGRAM_BOT_TOKEN",
    "TELEGRAM_WEBHOOK_SECRET",
    "TUYA_ACCESS_ID",
    "TUYA_ACCESS_SECRET",
    "TUYA_DEVICE_ID",
    "GEMINI_API_KEY",
)

_AC_SECRET_ATTRS: tuple[str, ...] = ("device_id", "access_id", "access_secret")
_BOT_URL_RE = re.compile(r"/bot[^/\s]+/")
_BOT_TOKEN_RE = re.compile(r"\b\d{6,}:[A-Za-z0-9_-]{20,}\b")
_BEARER_RE = re.compile(r"(Bearer\s+)[A-Za-z0-9._~+/=-]+", re.IGNORECASE)
_GEMINI_KEY_RE = re.compile(r"AIza[0-9A-Za-z_-]{20,}")
_TRACEBACK_BLOCK_RE = re.compile(
    r"Traceback \(most recent call last\):.*?(?:\n\n|\Z)",
    re.DOTALL,
)
_FILE_FRAME_RE = re.compile(r'^\s*File\s+"[^"]+",\s+line\s+\d+.*$', re.MULTILINE)


def collect_ac_secrets(ac: Any, extra_secrets: Iterable[str] = ()) -> tuple[str, ...]:
    """Collect runtime secret attributes from an AC client instance plus explicit secrets."""
    values: list[str] = [str(s).strip() for s in extra_secrets if str(s or "").strip()]
    for attr in _AC_SECRET_ATTRS:
        val = getattr(ac, attr, "")
        if isinstance(val, str) and val.strip():
            values.append(val.strip())
    return tuple(values)


def collect_known_secrets(extra_secrets: Iterable[str] = ()) -> tuple[str, ...]:
    """Gather non-empty configured secrets from env vars and explicit caller values."""
    values: set[str] = set()
    for name in DEFAULT_SECRET_ENV_NAMES:
        val = os.getenv(name, "").strip()
        if val:
            values.add(val)
    for raw in extra_secrets:
        cleaned = str(raw or "").strip()
        if cleaned:
            values.add(cleaned)
    # Longest first prevents shorter substrings from partially redacting longer secrets.
    return tuple(sorted(values, key=len, reverse=True))


def redact_bot_token(text: str, token: str = "") -> str:
    """Redact Telegram `/bot<TOKEN>/` URL paths and raw token occurrences."""
    scrubbed = _BOT_URL_RE.sub(f"/bot{_REDACTED}/", text)
    cleaned_token = token.strip()
    if cleaned_token:
        scrubbed = scrubbed.replace(cleaned_token, _REDACTED)
    scrubbed = _BOT_TOKEN_RE.sub(_REDACTED, scrubbed)
    return scrubbed


def sanitize_outbound_text(
    text: str,
    *,
    secrets: Iterable[str] = (),
    max_length: int = DEFAULT_MAX_MESSAGE_LENGTH,
) -> str:
    """Scrub secrets, device IDs, bot URLs, and Python tracebacks from outbound chat text."""
    scrubbed = str(text or "")
    scrubbed = _TRACEBACK_BLOCK_RE.sub("[traceback omitted]\n", scrubbed)
    scrubbed = _FILE_FRAME_RE.sub("[stack frame omitted]", scrubbed)
    scrubbed = _BOT_URL_RE.sub(f"/bot{_REDACTED}/", scrubbed)
    scrubbed = _BEARER_RE.sub(rf"\1{_REDACTED}", scrubbed)
    scrubbed = _GEMINI_KEY_RE.sub(_REDACTED, scrubbed)
    scrubbed = _BOT_TOKEN_RE.sub(_REDACTED, scrubbed)

    for secret in collect_known_secrets(secrets):
        scrubbed = scrubbed.replace(secret, _REDACTED)

    scrubbed = re.sub(r"\n{3,}", "\n\n", scrubbed).strip()
    if max_length > 0 and len(scrubbed) > max_length:
        if max_length <= 3:
            scrubbed = scrubbed[:max_length]
        else:
            scrubbed = scrubbed[: max_length - 3].rstrip() + "..."
    return scrubbed


__all__ = [
    "DEFAULT_MAX_MESSAGE_LENGTH",
    "DEFAULT_SECRET_ENV_NAMES",
    "collect_ac_secrets",
    "collect_known_secrets",
    "redact_bot_token",
    "sanitize_outbound_text",
]
