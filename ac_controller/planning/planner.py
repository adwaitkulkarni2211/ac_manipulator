"""Prompt construction and structured command planning for Carrier AC."""

from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone, tzinfo
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ac_controller.ac.models import ACState
from ac_controller.config import get_config

from .llm import GeminiProvider, LLMError, LLMProvider

logger = logging.getLogger(__name__)

DEFAULT_TIMEZONE = "Asia/Kolkata"
VALID_PLAN_STATUSES = ("ok", "clarification_needed", "unsupported")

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
            "description": "Ordered sequence of atomic DP phases. Empty when status is not ok.",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "phase": {
                        "type": "INTEGER",
                        "description": "1-based sequential phase number.",
                    },
                    "delay_s": {
                        "type": "INTEGER",
                        "description": "Non-negative integer seconds to wait before executing this phase (from now for Phase 1, or from Phase N-1 completion for Phase N).",
                    },
                    "note": {
                        "type": "STRING",
                        "description": "Brief explanation of this step.",
                    },
                    "params": {
                        "type": "OBJECT",
                        "description": "Atomic writable Tuya DP properties to issue in this phase.",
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
                            "step": {"type": "BOOLEAN"},
                        },
                    },
                },
                "required": ["phase", "delay_s", "params"],
            },
        },
    },
    "required": ["status", "summary", "commands"],
}


def resolve_timezone(tz_name: str | None = None) -> tzinfo:
    """Resolve an IANA timezone name with a safe Windows fallback for Asia/Kolkata/UTC."""
    raw_tz = tz_name if tz_name is not None else get_config().get("planner", {}).get("timezone", DEFAULT_TIMEZONE)
    name = str(raw_tz).strip() or DEFAULT_TIMEZONE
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
    """Single atomic DP command phase returned by the LLM planner."""

    phase: int
    delay_s: int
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

        for key in ("phase", "delay_s"):
            if key not in data:
                raise LLMError(f"Command entry missing required key {key!r}.")

        raw_phase = data["phase"]
        raw_delay = data["delay_s"]
        if isinstance(raw_phase, bool) or not isinstance(raw_phase, int):
            raise LLMError(f"Command 'phase' must be an integer, got {raw_phase!r}.")
        if isinstance(raw_delay, bool) or not isinstance(raw_delay, int):
            raise LLMError(f"Command 'delay_s' must be an integer, got {raw_delay!r}.")

        return cls(
            phase=raw_phase,
            delay_s=raw_delay,
            params=params,
            note=str(data.get("note") or ""),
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
        return {
            "status": self.status,
            "summary": self.summary,
            "commands": [asdict(cmd) for cmd in self.commands],
        }


class ACPlanner:
    """Converts plain-English requests into structured AC command plans via an LLMProvider."""

    def __init__(
        self,
        provider: LLMProvider | None = None,
        *,
        tz_name: str | None = None,
        system_prompt: str | None = None,
    ) -> None:
        self._provider = provider
        self.tz_name = tz_name
        self.system_prompt = system_prompt

    def _get_provider(self) -> LLMProvider:
        if self._provider is not None:
            return self._provider
        return GeminiProvider()

    def plan(
        self,
        user_text: str,
        *,
        now: datetime | None = None,
        state: ACState | None = None,
    ) -> ACCommandPlan:
        """Send a plain-English request to the LLM and return the parsed command set."""
        planner_cfg = get_config()["planner"] if (self.tz_name is None or self.system_prompt is None) else {}
        tz_name = self.tz_name if self.tz_name is not None else str(planner_cfg["timezone"]).strip()
        system_prompt = self.system_prompt if self.system_prompt is not None else str(planner_cfg["system_prompt"]).strip()
        user_prompt = build_user_prompt(
            user_text,
            now=now,
            tz_name=tz_name,
            state=state,
        )
        logger.info("Sending planner prompt: %s", user_prompt)
        raw = self._get_provider().generate_json(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            response_schema=COMMAND_PLAN_SCHEMA,
        )
        logger.info("Parsed LLM plan JSON: %s", json.dumps(raw, indent=2))
        return ACCommandPlan.from_dict(raw)


__all__ = [
    "ACCommandPlan",
    "ACPlanner",
    "COMMAND_PLAN_SCHEMA",
    "DEFAULT_TIMEZONE",
    "PlannedCommand",
    "VALID_PLAN_STATUSES",
    "build_user_prompt",
    "resolve_timezone",
    "sanitize_state_for_prompt",
]
