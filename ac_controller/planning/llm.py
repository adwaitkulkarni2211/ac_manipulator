"""LLM provider interface and Google Gemini REST client."""

from __future__ import annotations

import json
import logging
from typing import Any, Protocol

import httpx

from ac_controller.config import get_config, get_secret

logger = logging.getLogger(__name__)

DEFAULT_GEMINI_MODEL = "gemini-3.8-flash"
DEFAULT_FALLBACK_MODELS: tuple[str, ...] = ("gemini-3.6-flash", "gemini-3.5-flash-lite")
GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta/models"
_FAILOVER_STATUS_CODES = frozenset({429, 500, 502, 503, 504})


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
    """Raised for 4xx client/config errors that should not fail over or retry."""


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


class GeminiProvider:
    """Google Gemini API provider using the AI Studio REST `generateContent` endpoint."""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        model: str | None = None,
        fallback_models: tuple[str, ...] | list[str] | None = None,
        thinking_level: str | None = None,
        timeout_s: float | None = None,
        temperature: float | None = None,
        http_client: httpx.Client | None = None,
    ) -> None:
        gemini_cfg = get_config().get("gemini", {})
        self.api_key = (api_key if api_key is not None else get_secret("GEMINI_API_KEY")).strip()
        self.model = str(model if model is not None else gemini_cfg.get("model", DEFAULT_GEMINI_MODEL)).strip() or DEFAULT_GEMINI_MODEL
        if fallback_models is not None:
            raw_fallbacks = tuple(str(m).strip() for m in fallback_models if m and str(m).strip())
        else:
            raw_fallbacks = tuple(str(m).strip() for m in gemini_cfg.get("fallback_models", DEFAULT_FALLBACK_MODELS) if str(m).strip())
        self.fallback_models: tuple[str, ...] = tuple(
            dict.fromkeys(m for m in raw_fallbacks if m != self.model)
        )
        raw_thinking = thinking_level if thinking_level is not None else gemini_cfg.get("thinking_level")
        self.thinking_level = str(raw_thinking).strip().upper() if raw_thinking and str(raw_thinking).strip() else None
        self.timeout_s = float(gemini_cfg.get("timeout_s", 30.0) if timeout_s is None else timeout_s)
        self.temperature = float(gemini_cfg.get("temperature", 0.1) if temperature is None else temperature)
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
            logger.error("GEMINI_API_KEY is missing; cannot call Gemini.")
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
        used_model = self.model
        for candidate_model in self._model_candidates():
            try:
                logger.info("Calling Gemini model '%s'...", candidate_model)
                raw_payload = self._post_once(
                    model=candidate_model,
                    body=body,
                    headers=headers,
                )
                used_model = candidate_model
                break
            except _NonRetryableLLMError as exc:
                logger.error("Gemini model '%s' returned non-retryable error: %s", candidate_model, exc)
                raise
            except LLMError as exc:
                logger.warning("Gemini model '%s' failed; failing over: %s", candidate_model, exc)
                last_err = exc
        else:
            logger.error("All Gemini models %s failed: %s", self._model_candidates(), last_err)
            raise LLMError(f"All Gemini models {self._model_candidates()} failed: {last_err}")

        raw_text = _extract_gemini_text(raw_payload)
        logger.info("Gemini (%s) raw response: %s", used_model, raw_text)
        try:
            parsed = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            logger.error("Gemini (%s) returned invalid JSON: %s\nRaw body: %s", used_model, exc, raw_text)
            raise LLMError(f"Gemini returned invalid JSON: {exc}") from exc

        if not isinstance(parsed, dict):
            logger.error("Expected JSON object from Gemini (%s), got %s.", used_model, type(parsed).__name__)
            raise LLMError(f"Expected JSON object from Gemini, got {type(parsed).__name__}.")
        return parsed

    def _post_once(
        self,
        *,
        model: str,
        body: dict[str, Any],
        headers: dict[str, str],
    ) -> dict[str, Any]:
        try:
            resp = self._send_request(model=model, body=body, headers=headers)
        except httpx.RequestError as exc:
            raise LLMError(f"Gemini API request failed ({model}): {exc}") from exc

        if resp.status_code in _FAILOVER_STATUS_CODES:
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


__all__ = [
    "DEFAULT_FALLBACK_MODELS",
    "DEFAULT_GEMINI_MODEL",
    "GEMINI_API_BASE",
    "GeminiProvider",
    "LLMError",
    "LLMProvider",
]
