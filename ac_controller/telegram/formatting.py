"""Telegram reply formatters and allowlist parsing helpers."""

from __future__ import annotations

import json
from collections.abc import Iterable
from typing import TYPE_CHECKING

from ac_controller.ac.models import ACState
from ac_controller.planning.planner import ACCommandPlan

if TYPE_CHECKING:
    from ac_controller.execution.schedulers.base import ScheduledPhase

HELP_TEXT = (
    "Carrier AC Bot Commands:\n"
    "- /status — Show live AC state and next scheduled task\n"
    "- /cancel — Clear queued tasks and any active hardware timer\n"
    "- /off — Turn AC off now and blank standby LED in 2s\n"
    "- /led_off — Turn display and Wi-Fi LED off\n"
    "- /help — Show this message\n\n"
    "Plain-English examples:\n"
    '- "Turn on at 25C and blank display"\n'
    '- "Turn off in 30 minutes"\n'
    '- "Set fan to low and temp to 26"'
)


def parse_allowed_chat_ids(raw: str | Iterable[int | str] | None) -> tuple[int, ...]:
    """Parse a single chat ID or comma-separated allowlist into unique ordered ints."""
    if raw is None:
        return ()
    if isinstance(raw, str):
        tokens = [part.strip() for part in raw.split(",")]
    else:
        tokens = [str(part).strip() for part in raw]

    result: list[int] = []
    seen: set[int] = set()
    for token in tokens:
        if not token:
            continue
        chat_id = int(token)
        if chat_id not in seen:
            seen.add(chat_id)
            result.append(chat_id)
    return tuple(result)


def format_hardware_notes(plan: ACCommandPlan) -> list[str]:
    """Derive concise beep/LED behavior notes from a validated plan's DP sequence."""
    notes: list[str] = []
    has_power = any("Power" in cmd.params for cmd in plan.commands)
    has_led_off = any(cmd.params.get("digit_light") is False for cmd in plan.commands)
    led_off_seen = False
    has_silent_after_led_off = False
    for cmd in plan.commands:
        if cmd.params.get("Power") is True or cmd.params.get("Power") is False:
            led_off_seen = False
        elif led_off_seen and cmd.params and cmd.params.get("digit_light") is not True:
            has_silent_after_led_off = True
        if cmd.params.get("digit_light") is False:
            led_off_seen = True

    if has_power:
        notes.append("Power changes beep once and reset the display LED on.")
    if has_led_off:
        notes.append("Blanking the LED (digit_light=False) beeps once.")
    if has_silent_after_led_off:
        notes.append("Updates sent while the LED is off run silently (0 beeps).")
    elif not has_power and not has_led_off and plan.commands:
        notes.append("No beep if the display LED is already off.")
    return notes


def format_status_message(
    state: ACState,
    pending_tasks: list[ScheduledPhase],
    *,
    now_epoch_s: float,
) -> str:
    """Format a concise Telegram `/status` reply."""
    power_label = "ON" if state.power is True else ("OFF" if state.power is False else "Unknown")
    lines = [
        f"AC Status: {power_label} (online={state.online})",
        f"Temp: {state.temp_set}C target | {state.temp_current}C room",
        f"Mode: {state.mode} | Fan: {state.fan_speed}",
        f"LED (digit_light): {state.digit_light}",
        f"Timers: count_on={state.count_on_min or 0}m | count_off={state.count_off_min or 0}m",
    ]
    if pending_tasks:
        nxt = pending_tasks[0]
        if nxt.run_at_epoch_s is not None:
            wait_s = max(0, int(round(nxt.run_at_epoch_s - now_epoch_s)))
            wait_label = f"in {wait_s}s"
        else:
            wait_label = f"delay_s={nxt.delay_s}s"
        lines.append(
            f"Next scheduled ({len(pending_tasks)} pending): "
            f"{nxt.plan_id} phase {nxt.phase.phase} {wait_label} {json.dumps(nxt.phase.params)}"
        )
    else:
        lines.append("Next scheduled: none")
    return "\n".join(lines)


__all__ = [
    "HELP_TEXT",
    "format_hardware_notes",
    "format_status_message",
    "parse_allowed_chat_ids",
]
