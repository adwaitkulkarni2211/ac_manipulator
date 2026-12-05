"""LLM provider interface and Google Gemini REST client."""

from __future__ import annotations

import json
import os
import time
from typing import Any, Protocol

import httpx
from dotenv import load_dotenv

DEFAULT_GEMINI_MODEL = "gemini-3.8-flash"
DEFAULT_FALLBACK_MODELS: tuple[str, ...] = ("gemini-3.6-flash", "gemini-3.5-flash-lite")
GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta/models"
_RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})


class LLMError(RuntimeError):
    """Raised when an LLM API call or response parsing fails."""


class LLMProvider(Protocol):
    """Minimal provider interface for structured JSON generation."""

    def generate_json(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        response_schema: dict[str, Any],
    ) -> dict[str, Any]:
        """Send a prompt and return a parsed JSON object matching `response_schema`."""
        ...


class _NonRetryableLLMError(LLMError):
    """Raised for 4xx client/config errors that should not be retried."""


def _parse_retry_after(header_val: str | None) -> float | None:
    if not header_val:
        return None
    try:
        delay = float(header_val.strip())
    except ValueError:
        return None
    return max(0.0, delay)


def _extract_gemini_text(payload: dict[str, Any]) -> str:
    prompt_feedback = payload.get("promptFeedback")
    if isinstance(prompt_feedback, dict) and prompt_feedback.get("blockReason"):
        raise LLMError(f"Gemini blocked the prompt: {prompt_feedback.get('blockReason')}.")

    candidates = payload.get("candidates")
    if not isinstance(candidates, list) or not candidates:
        raise LLMError(f"Gemini returned no candidates: {payload}")

    first = candidates[0]
    if not isinstance(first, dict):
        raise LLMError(f"Unexpected Gemini candidate payload: {first!r}")

    finish_reason = first.get("finishReason")
    if finish_reason and finish_reason not in ("STOP", "MAX_TOKENS"):
        raise LLMError(f"Gemini generation stopped abnormally (finishReason={finish_reason}).")

    content = first.get("content") or {}
    parts = content.get("parts") or []
    texts = [
        p.get("text", "")
        for p in parts
        if isinstance(p, dict) and not p.get("thought") and isinstance(p.get("text"), str)
    ]
    raw_text = "".join(texts).strip()
    if not raw_text:
        raise LLMError(f"Gemini returned an empty response body: {payload}")
    return raw_text


def _parse_fallback_models(raw: str | None) -> tuple[str, ...]:
    if raw is None:
        return DEFAULT_FALLBACK_MODELS
    return tuple(m.strip() for m in raw.split(",") if m.strip())


class GeminiProvider:
    """Google Gemini API provider using the AI Studio REST `generateContent` endpoint."""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        model: str | None = None,
        fallback_models: tuple[str, ...] | list[str] | None = None,
        thinking_level: str | None = None,
        timeout_s: float = 30.0,
        retries: int = 3,
        backoff_s: float = 1.0,
        temperature: float = 0.1,
        http_client: httpx.Client | None = None,
    ) -> None:
        load_dotenv()
        self.api_key = (api_key if api_key is not None else os.getenv("GEMINI_API_KEY", "")).strip()
        self.model = (
            (model if model is not None else os.getenv("GEMINI_MODEL", DEFAULT_GEMINI_MODEL)).strip()
            or DEFAULT_GEMINI_MODEL
        )
        if fallback_models is not None:
            raw_fallbacks = tuple(m.strip() for m in fallback_models if m and m.strip())
        else:
            raw_fallbacks = _parse_fallback_models(os.getenv("GEMINI_FALLBACK_MODELS"))
        self.fallback_models: tuple[str, ...] = tuple(
            dict.fromkeys(m for m in raw_fallbacks if m != self.model)
        )
        raw_thinking = thinking_level if thinking_level is not None else os.getenv("GEMINI_THINKING_LEVEL")
        self.thinking_level = raw_thinking.strip().upper() if raw_thinking and raw_thinking.strip() else None
        self.timeout_s = timeout_s
        self.retries = max(1, retries)
        self.backoff_s = max(0.0, backoff_s)
        self.temperature = temperature
        self._http_client = http_client

    def _endpoint(self, model: str | None = None) -> str:
        target = model or self.model
        return f"{GEMINI_API_BASE}/{target}:generateContent"

    def _model_candidates(self) -> tuple[str, ...]:
        return (self.model, *self.fallback_models)

    def generate_json(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        response_schema: dict[str, Any],
    ) -> dict[str, Any]:
        if not self.api_key:
            raise LLMError("GEMINI_API_KEY is required.")

        gen_config: dict[str, Any] = {
            "temperature": self.temperature,
            "responseMimeType": "application/json",
            "responseSchema": response_schema,
        }
        if self.thinking_level:
            gen_config["thinkingConfig"] = {"thinkingLevel": self.thinking_level}

        body: dict[str, Any] = {
            "systemInstruction": {
                "parts": [{"text": system_prompt}],
            },
            "contents": [
                {
                    "role": "user",
                    "parts": [{"text": user_prompt}],
                }
            ],
            "generationConfig": gen_config,
        }
        headers = {
            "Content-Type": "application/json",
            "x-goog-api-key": self.api_key,
        }

        last_err: Exception | None = None
        for candidate_model in self._model_candidates():
            try:
                raw_payload = self._post_with_retries(
                    model=candidate_model,
                    body=body,
                    headers=headers,
                )
                break
            except _NonRetryableLLMError:
                raise
            except LLMError as exc:
                last_err = exc
        else:
            raise LLMError(f"All Gemini models {self._model_candidates()} failed: {last_err}")

        raw_text = _extract_gemini_text(raw_payload)
        try:
            parsed = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            raise LLMError(f"Gemini returned invalid JSON: {exc}") from exc

        if not isinstance(parsed, dict):
            raise LLMError(f"Expected JSON object from Gemini, got {type(parsed).__name__}.")
        return parsed

    def _post_with_retries(
        self,
        *,
        model: str,
        body: dict[str, Any],
        headers: dict[str, str],
    ) -> dict[str, Any]:
        last_err: Exception | None = None
        for attempt in range(1, self.retries + 1):
            retry_delay: float | None = None
            try:
                resp = self._send_request(model=model, body=body, headers=headers)
                if resp.status_code in _RETRYABLE_STATUS_CODES:
                    retry_delay = _parse_retry_after(resp.headers.get("Retry-After"))
                    raise LLMError(
                        f"Gemini API transient HTTP {resp.status_code} ({model}): {resp.text[:300]}"
                    )
                if resp.status_code >= 400:
                    raise _NonRetryableLLMError(
                        f"Gemini API HTTP {resp.status_code} ({model}): {resp.text[:300]}"
                    )
                data = resp.json()
                if not isinstance(data, dict):
                    raise LLMError(f"Unexpected Gemini JSON envelope type: {type(data).__name__}")
                return data
            except _NonRetryableLLMError:
                raise
            except httpx.RequestError as exc:
                last_err = LLMError(f"Gemini API request failed ({model}): {exc}")
            except LLMError as exc:
                last_err = exc

            if attempt < self.retries:
                sleep_s = retry_delay if retry_delay is not None else self.backoff_s * (2 ** (attempt - 1))
                if sleep_s > 0:
                    time.sleep(sleep_s)

        raise LLMError(f"Gemini model '{model}' failed after {self.retries} attempt(s): {last_err}")

    def _send_request(
        self,
        *,
        model: str,
        body: dict[str, Any],
        headers: dict[str, str],
    ) -> httpx.Response:
        if self._http_client is not None:
            return self._http_client.post(
                self._endpoint(model),
                headers=headers,
                json=body,
                timeout=self.timeout_s,
            )
        with httpx.Client(timeout=self.timeout_s) as client:
            return client.post(self._endpoint(model), headers=headers, json=body)
