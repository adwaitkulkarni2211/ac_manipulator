"""Prompt construction and structured command planning for Carrier AC."""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone, tzinfo
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .client import ACState
from .llm import GeminiProvider, LLMError, LLMProvider

DEFAULT_TIMEZONE = "Asia/Kolkata"
VALID_PLAN_STATUSES = ("ok", "clarification_needed", "unsupported")
VALID_ACTIONS = ("turn_on", "turn_off", "set_properties", "step_louver")

COMMAND_PLAN_SCHEMA: dict[str, Any] = {
    "type": "OBJECT",
    "properties": {
        "status": {
            "type": "STRING",
            "enum": list(VALID_PLAN_STATUSES),
            "description": "ok when commands are generated, clarification_needed if ambiguous, unsupported if impossible.",
        },
        "summary": {
            "type": "STRING",
            "description": "Short confirmation of the plan in local time, or a concise question/reason if not ok.",
        },
        "commands": {
            "type": "ARRAY",
            "description": "Ordered sequence of AC commands. Empty when status is not ok.",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "phase": {
                        "type": "INTEGER",
                        "description": "1-based sequential phase number.",
                    },
                    "action": {
                        "type": "STRING",
                        "enum": list(VALID_ACTIONS),
                        "description": "Controller operation to execute.",
                    },
                    "immediate": {
                        "type": "BOOLEAN",
                        "description": "True if executed immediately; False if scheduled for execute_at.",
                    },
                    "execute_at": {
                        "type": "STRING",
                        "description": "ISO-8601 local timestamp with timezone offset (e.g. 2026-12-05T23:30:00+05:30).",
                    },
                    "note": {
                        "type": "STRING",
                        "description": "Brief explanation of this step.",
                    },
                    "params": {
                        "type": "OBJECT",
                        "description": "Parameters for this command (only include fields relevant to this action).",
                        "properties": {
                            "Power": {"type": "BOOLEAN"},
                            "temp_set": {"type": "INTEGER"},
                            "mode": {
                                "type": "STRING",
                                "enum": ["auto", "cold", "hot", "wet", "wind"],
                            },
                            "windspeed": {
                                "type": "STRING",
                                "enum": ["1", "2", "3", "4"],
                            },
                            "digit_light": {"type": "BOOLEAN"},
                            "mute": {"type": "BOOLEAN"},
                            "turbo": {"type": "BOOLEAN"},
                            "eco": {"type": "BOOLEAN"},
                            "sleep": {"type": "BOOLEAN"},
                            "flexicool": {
                                "type": "STRING",
                                "enum": ["FC0", "FC1", "FC2", "FC3", "FC4", "FC5"],
                            },
                            "vertical_shake": {
                                "type": "STRING",
                                "enum": ["0", "1"],
                            },
                            "horizontal_shake": {
                                "type": "STRING",
                                "enum": ["0", "1"],
                            },
                            "count_on": {"type": "INTEGER"},
                            "count_off": {"type": "INTEGER"},
                            "louver_steps": {"type": "INTEGER"},
                            "keep_leds_off": {"type": "BOOLEAN"},
                        },
                    },
                },
                "required": ["phase", "action", "immediate", "execute_at", "params"],
            },
        },
    },
    "required": ["status", "summary", "commands"],
}

_SYSTEM_PROMPT = """You translate plain-English Carrier AC requests into a JSON command plan.

Capabilities & params:
- turn_on: params may include temp_set (17..30 C), mode (auto|cold|hot|wet|wind), windspeed (1=low|2=med|3=high|4=auto), digit_light (default false), mute, louver_steps (>=1).
- turn_off: params may include keep_leds_off (default true).
- set_properties: silent DP updates when Power does not change; params may include temp_set, mode, windspeed, digit_light, mute, turbo, eco, sleep, flexicool (FC0..FC5), vertical_shake ("0"|"1"), horizontal_shake ("0"|"1"), count_on (1..1440 min), count_off (30..1440 min, or 0 to clear).
- step_louver: params must include louver_steps (>=1).

Hardware rules:
1. count_off only works for >=30 minutes. For off-delays <30 min, schedule a future turn_off phase instead.
2. count_on and count_off share one timer slot: NEVER set both in the same phase or arm count_on before an active count_off has powered the AC off.
3. Prefer silent hardware timers (count_off >=30m, count_on) over loud Power toggles when possible:
   - After count_off expires, the AC turns off and resets digit_light=true; schedule digit_light=false ~1 min after expiry (or right before arming count_on).
   - Before arming count_on, ensure digit_light=false so arming is silent.
   - count_on powers on silently with digit_light=true and a ~15s "CL" startup window; schedule set_properties {digit_light: false} 20s after wake time.
4. Use local ISO-8601 timestamps with timezone offset. Roll clock times to tomorrow if already passed.
5. Only include AC settings (temp_set, mode, windspeed, mute, etc.) that the user explicitly requested; do not invent unrequested defaults.
6. Give every phase a unique execute_at timestamp (stagger dependent steps by ~5s, e.g. digit_light=false at +20s after wake, then count_off at +25s).
7. If the request is ambiguous (e.g. missing AM/PM) or unsupported, return status="clarification_needed" or "unsupported" with commands=[]."""


def resolve_timezone(tz_name: str | None = None) -> tzinfo:
    """Resolve an IANA timezone name with a safe Windows fallback for Asia/Kolkata/UTC."""
    name = (tz_name or os.getenv("AC_TIMEZONE", DEFAULT_TIMEZONE)).strip() or DEFAULT_TIMEZONE
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError:
        if name == "Asia/Kolkata":
            return timezone(timedelta(hours=5, minutes=30), name="Asia/Kolkata")
        if name.upper() == "UTC":
            return timezone.utc
        raise


def sanitize_state_for_prompt(state: ACState | None) -> dict[str, Any] | None:
    """Extract only non-sensitive AC runtime fields for the LLM prompt."""
    if state is None:
        return None
    raw = {
        "power": state.power,
        "temp_set": state.temp_set,
        "temp_current": state.temp_current,
        "mode": state.mode,
        "windspeed": state.fan_speed,
        "digit_light": state.digit_light,
        "count_on": state.count_on_min,
        "count_off": state.count_off_min,
    }
    return {k: v for k, v in raw.items() if v is not None}


def build_user_prompt(
    user_text: str,
    *,
    now: datetime | None = None,
    tz_name: str | None = None,
    state: ACState | None = None,
) -> str:
    """Build a minimal, privacy-safe user prompt with local time and optional AC state."""
    cleaned = user_text.strip()
    if not cleaned:
        raise ValueError("User prompt text must not be empty.")

    tz = resolve_timezone(tz_name)
    local_now = now.astimezone(tz) if (now is not None and now.tzinfo is not None) else (
        now.replace(tzinfo=tz) if now is not None else datetime.now(tz)
    )
    tz_label = getattr(tz, "key", None) or local_now.tzname() or DEFAULT_TIMEZONE

    payload: dict[str, Any] = {
        "now": local_now.isoformat(timespec="seconds"),
        "timezone": tz_label,
        "request": cleaned,
    }
    safe_state = sanitize_state_for_prompt(state)
    if safe_state:
        payload["ac_state"] = safe_state
    return json.dumps(payload, separators=(",", ":"))


@dataclass(frozen=True)
class PlannedCommand:
    """Single command phase returned by the LLM planner."""

    phase: int
    action: str
    immediate: bool
    execute_at: str
    params: dict[str, Any] = field(default_factory=dict)
    note: str = ""

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PlannedCommand:
        if not isinstance(data, dict):
            raise LLMError(f"Command entry must be an object, got {type(data).__name__}.")
        raw_params = data.get("params")
        if raw_params is None:
            params: dict[str, Any] = {}
        elif isinstance(raw_params, dict):
            params = {k: v for k, v in raw_params.items() if v is not None}
        else:
            raise LLMError(f"Command params must be an object, got {type(raw_params).__name__}.")

        for key in ("phase", "action", "immediate", "execute_at"):
            if key not in data:
                raise LLMError(f"Command entry missing required key {key!r}.")

        return cls(
            phase=int(data["phase"]),
            action=str(data["action"]),
            immediate=bool(data["immediate"]),
            execute_at=str(data["execute_at"]),
            params=params,
            note=str(data.get("note", "")),
        )


@dataclass(frozen=True)
class ACCommandPlan:
    """Structured plan returned by the LLM before hardware validation."""

    status: str
    summary: str
    commands: tuple[PlannedCommand, ...] = ()

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ACCommandPlan:
        if not isinstance(data, dict):
            raise LLMError(f"Plan payload must be an object, got {type(data).__name__}.")
        for required_key in ("status", "summary", "commands"):
            if required_key not in data:
                raise LLMError(f"LLM plan missing required key {required_key!r}.")

        raw_commands = data["commands"]
        if not isinstance(raw_commands, list):
            raise LLMError(f"'commands' must be a list, got {type(raw_commands).__name__}.")

        return cls(
            status=str(data["status"]),
            summary=str(data["summary"]),
            commands=tuple(PlannedCommand.from_dict(item) for item in raw_commands),
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class ACPlanner:
    """Converts plain-English requests into structured AC command plans via an LLMProvider."""

    def __init__(
        self,
        provider: LLMProvider | None = None,
        *,
        tz_name: str | None = None,
    ) -> None:
        self._provider = provider
        self.tz_name = tz_name

    def _get_provider(self) -> LLMProvider:
        if self._provider is None:
            self._provider = GeminiProvider()
        return self._provider

    def plan(
        self,
        user_text: str,
        *,
        now: datetime | None = None,
        state: ACState | None = None,
    ) -> ACCommandPlan:
        """Send a plain-English request to the LLM and return the parsed command set."""
        user_prompt = build_user_prompt(
            user_text,
            now=now,
            tz_name=self.tz_name,
            state=state,
        )
        raw = self._get_provider().generate_json(
            system_prompt=_SYSTEM_PROMPT,
            user_prompt=user_prompt,
            response_schema=COMMAND_PLAN_SCHEMA,
        )
        return ACCommandPlan.from_dict(raw)
