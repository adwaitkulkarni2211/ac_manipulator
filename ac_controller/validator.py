"""Hardware-aware validation for LLM-generated AC command plans."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from .client import ACState
from .dps import DP_BY_CODE
from .planner import (
    ACCommandPlan,
    PlannedCommand,
    VALID_ACTIONS,
    VALID_PLAN_STATUSES,
    resolve_timezone,
)

MIN_COUNT_OFF_MINUTES = 30
POST_ON_CL_WINDOW_SECONDS = 16
_IMMEDIATE_PAST_GRACE_SECONDS = 120

_TURN_ON_DP_PARAMS = frozenset({"temp_set", "mode", "windspeed", "digit_light", "xled", "mute"})
_TURN_ON_PARAMS = _TURN_ON_DP_PARAMS | frozenset({"louver_steps"})
_TURN_OFF_PARAMS = frozenset({"keep_leds_off"})
_STEP_LOUVER_PARAMS = frozenset({"louver_steps"})
_SET_PROPERTIES_FORBIDDEN_PARAMS = frozenset({"Power", "louver_steps", "keep_leds_off", "step"})


class PlanValidationError(ValueError):
    """Raised when an ACCommandPlan violates hardware or scheduling constraints."""

    def __init__(self, errors: list[str] | tuple[str, ...]) -> None:
        self.errors = tuple(errors)
        super().__init__("; ".join(self.errors))


@dataclass(frozen=True)
class ValidatedPlan:
    """Validated command plan along with non-fatal advisory warnings."""

    plan: ACCommandPlan
    warnings: tuple[str, ...] = ()


def _parse_iso_aware(ts: str, phase: int) -> datetime | None:
    try:
        dt = datetime.fromisoformat(ts)
    except ValueError:
        return None
    if dt.tzinfo is None or dt.utcoffset() is None:
        return None
    return dt


def _coerce_positive_int(val: Any, name: str, phase: int, errors: list[str]) -> int | None:
    if isinstance(val, bool) or not isinstance(val, int):
        errors.append(f"Phase {phase}: '{name}' must be an integer, got {val!r}.")
        return None
    if val < 1:
        errors.append(f"Phase {phase}: '{name}' must be >= 1, got {val}.")
        return None
    return val


def _validate_dp_param(code: str, value: Any, phase: int, errors: list[str]) -> Any:
    spec = DP_BY_CODE.get(code)
    if spec is None:
        errors.append(f"Phase {phase}: unknown AC DP code {code!r}.")
        return None
    try:
        return spec.coerce(value)
    except ValueError as exc:
        errors.append(f"Phase {phase}: {exc}")
        return None


def _validate_command_params(cmd: PlannedCommand, errors: list[str]) -> dict[str, Any]:
    params = cmd.params
    coerced: dict[str, Any] = {}

    if cmd.action == "turn_on":
        for key, val in params.items():
            if key not in _TURN_ON_PARAMS:
                errors.append(f"Phase {cmd.phase}: unsupported turn_on param {key!r}.")
                continue
            if key == "louver_steps":
                parsed = _coerce_positive_int(val, "louver_steps", cmd.phase, errors)
                if parsed is not None:
                    coerced[key] = parsed
            else:
                res = _validate_dp_param(key, val, cmd.phase, errors)
                if res is not None:
                    coerced[key] = res
        return coerced

    if cmd.action == "turn_off":
        for key, val in params.items():
            if key not in _TURN_OFF_PARAMS:
                errors.append(f"Phase {cmd.phase}: unsupported turn_off param {key!r}.")
                continue
            if not isinstance(val, bool):
                errors.append(f"Phase {cmd.phase}: 'keep_leds_off' must be a boolean, got {val!r}.")
                continue
            coerced[key] = val
        return coerced

    if cmd.action == "step_louver":
        if "louver_steps" not in params:
            errors.append(f"Phase {cmd.phase}: step_louver requires 'louver_steps'.")
        for key, val in params.items():
            if key not in _STEP_LOUVER_PARAMS:
                errors.append(f"Phase {cmd.phase}: unsupported step_louver param {key!r}.")
                continue
            parsed = _coerce_positive_int(val, "louver_steps", cmd.phase, errors)
            if parsed is not None:
                coerced[key] = parsed
        return coerced

    if cmd.action == "set_properties":
        if not params:
            errors.append(f"Phase {cmd.phase}: set_properties requires at least one DP parameter.")
            return coerced
        for key, val in params.items():
            if key in _SET_PROPERTIES_FORBIDDEN_PARAMS:
                errors.append(
                    f"Phase {cmd.phase}: '{key}' is not allowed in set_properties; use turn_on/turn_off/step_louver."
                )
                continue
            res = _validate_dp_param(key, val, cmd.phase, errors)
            if res is not None:
                coerced[key] = res
        return coerced

    errors.append(f"Phase {cmd.phase}: unsupported action {cmd.action!r}.")
    return coerced


def validate_plan(
    plan: ACCommandPlan,
    *,
    now: datetime | None = None,
    initial_state: ACState | None = None,
    tz_name: str | None = None,
) -> ValidatedPlan:
    """Validate an ACCommandPlan against DP bounds, timer exclusivity, CL window, and beep rules."""
    errors: list[str] = []
    warnings: list[str] = []

    if plan.status not in VALID_PLAN_STATUSES:
        errors.append(f"Invalid plan status {plan.status!r}; expected one of {VALID_PLAN_STATUSES}.")
        raise PlanValidationError(errors)

    if plan.status != "ok":
        if plan.commands:
            errors.append(f"Plan with status {plan.status!r} must have no commands.")
            raise PlanValidationError(errors)
        return ValidatedPlan(plan=plan, warnings=())

    if not plan.commands:
        errors.append("Plan with status 'ok' must contain at least one command.")
        raise PlanValidationError(errors)

    tz = resolve_timezone(tz_name)
    ref_now = (
        now.astimezone(tz)
        if (now is not None and now.tzinfo is not None)
        else (now.replace(tzinfo=tz) if now is not None else datetime.now(tz))
    )

    # Simulated hardware state across the timeline.
    sim_power: bool | None = initial_state.power if initial_state is not None else None
    sim_digit_light: bool | None = initial_state.digit_light if initial_state is not None else None
    active_count_off_at: datetime | None = (
        ref_now + timedelta(minutes=initial_state.count_off_min)
        if (initial_state is not None and initial_state.count_off_min)
        else None
    )
    active_count_on_at: datetime | None = (
        ref_now + timedelta(minutes=initial_state.count_on_min)
        if (initial_state is not None and initial_state.count_on_min)
        else None
    )
    last_wake_at: datetime | None = None

    prev_phase: int | None = None
    prev_dt: datetime | None = None

    for cmd in plan.commands:
        if cmd.phase < 1:
            errors.append(f"Phase {cmd.phase}: phase number must be >= 1.")
        elif prev_phase is not None and cmd.phase <= prev_phase:
            errors.append(f"Phase {cmd.phase}: phases must be strictly increasing (after {prev_phase}).")
        prev_phase = cmd.phase

        if cmd.action not in VALID_ACTIONS:
            errors.append(f"Phase {cmd.phase}: invalid action {cmd.action!r}.")
            continue

        dt = _parse_iso_aware(cmd.execute_at, cmd.phase)
        if dt is None:
            errors.append(
                f"Phase {cmd.phase}: execute_at {cmd.execute_at!r} must be an ISO-8601 timestamp with timezone offset."
            )
            continue

        if prev_dt is not None:
            if dt < prev_dt:
                errors.append(
                    f"Phase {cmd.phase}: execute_at ({dt.isoformat()}) is earlier than previous phase ({prev_dt.isoformat()})."
                )
            elif dt == prev_dt:
                warnings.append(
                    f"Phase {cmd.phase}: shares exact timestamp {dt.isoformat()} with the previous phase; consider staggering or merging."
                )
        prev_dt = dt

        if cmd.immediate:
            if dt < ref_now - timedelta(seconds=_IMMEDIATE_PAST_GRACE_SECONDS):
                errors.append(
                    f"Phase {cmd.phase}: immediate command timestamp ({dt.isoformat()}) is in the past relative to {ref_now.isoformat()}."
                )
        else:
            if dt <= ref_now - timedelta(seconds=5):
                errors.append(
                    f"Phase {cmd.phase}: scheduled timestamp ({dt.isoformat()}) is in the past relative to {ref_now.isoformat()}."
                )

        # Advance simulated timer completions that occurred before or at `dt`.
        if active_count_off_at is not None and dt >= active_count_off_at:
            sim_power = False
            sim_digit_light = True  # count_off expiry resets digit_light=True in firmware
            active_count_off_at = None
            last_wake_at = None
        if active_count_on_at is not None and dt >= active_count_on_at:
            sim_power = True
            sim_digit_light = True  # count_on wake resets digit_light=True in firmware
            last_wake_at = active_count_on_at
            active_count_on_at = None

        coerced = _validate_command_params(cmd, errors)

        # Enforce count_off >= 30 (unless clearing with 0) and timer exclusivity.
        count_on_val = coerced.get("count_on") if cmd.action == "set_properties" else None
        count_off_val = coerced.get("count_off") if cmd.action == "set_properties" else None

        if count_off_val is not None and 0 < count_off_val < MIN_COUNT_OFF_MINUTES:
            errors.append(
                f"Phase {cmd.phase}: count_off={count_off_val} is rejected by AC firmware (minimum {MIN_COUNT_OFF_MINUTES} min; use a scheduled turn_off phase for shorter delays)."
            )

        if count_on_val is not None and count_on_val > 0 and count_off_val is not None and count_off_val > 0:
            errors.append(
                f"Phase {cmd.phase}: cannot set count_on and count_off simultaneously (they share one firmware timer slot)."
            )

        if count_on_val is not None and count_on_val > 0:
            if active_count_off_at is not None and dt < active_count_off_at:
                errors.append(
                    f"Phase {cmd.phase}: cannot arm count_on={count_on_val} while count_off is still active until {active_count_off_at.isoformat()}."
                )
            if sim_power is True:
                errors.append(
                    f"Phase {cmd.phase}: cannot arm count_on={count_on_val} while AC power is already ON."
                )

        if count_off_val is not None and count_off_val > 0:
            if active_count_on_at is not None and dt < active_count_on_at:
                errors.append(
                    f"Phase {cmd.phase}: cannot arm count_off={count_off_val} while count_on is still active until {active_count_on_at.isoformat()}."
                )
            if sim_power is False:
                errors.append(
                    f"Phase {cmd.phase}: cannot arm count_off={count_off_val} while AC power is OFF."
                )

        # Enforce 16s "CL" startup window after count_on wake before blanking digit_light.
        if (
            cmd.action == "set_properties"
            and coerced.get("digit_light") is False
            and last_wake_at is not None
            and last_wake_at <= dt < last_wake_at + timedelta(seconds=POST_ON_CL_WINDOW_SECONDS)
        ):
            errors.append(
                f"Phase {cmd.phase}: digit_light=False at {dt.isoformat()} falls inside the {POST_ON_CL_WINDOW_SECONDS}s 'CL' startup window after wake ({last_wake_at.isoformat()})."
            )

        # Enforce beep-minimizing digit_light=False ordering before arming timers.
        arming_timer = (count_on_val is not None and count_on_val > 0) or (
            count_off_val is not None and count_off_val > 0
        )
        if arming_timer:
            setting_led_off_here = coerced.get("digit_light") is False
            if sim_digit_light is True and not setting_led_off_here:
                errors.append(
                    f"Phase {cmd.phase}: digit_light is ON (or reset by power transition); send digit_light=False before arming a timer to keep it silent."
                )

        # Update simulated state after this command executes.
        if cmd.action == "turn_on":
            sim_power = True
            # CarrierAC.turn_on defaults digit_light=False (applied after 16s delay).
            led_opt = coerced.get("digit_light", False)
            sim_digit_light = True if led_opt is None else bool(led_opt)
            active_count_off_at = None
            active_count_on_at = None
            last_wake_at = None
        elif cmd.action == "turn_off":
            sim_power = False
            keep_off = coerced.get("keep_leds_off", True)
            sim_digit_light = False if keep_off else True
            active_count_off_at = None
            active_count_on_at = None
            last_wake_at = None
        elif cmd.action == "set_properties":
            if "digit_light" in coerced:
                if coerced["digit_light"] is False and sim_digit_light is False:
                    warnings.append(
                        f"Phase {cmd.phase}: digit_light is already False; re-sending digit_light=False may cause an extra beep."
                    )
                sim_digit_light = coerced["digit_light"]
            if count_off_val is not None:
                active_count_off_at = (
                    dt + timedelta(minutes=count_off_val) if count_off_val > 0 else None
                )
            if count_on_val is not None:
                active_count_on_at = (
                    dt + timedelta(minutes=count_on_val) if count_on_val > 0 else None
                )

    if errors:
        raise PlanValidationError(errors)

    return ValidatedPlan(plan=plan, warnings=tuple(warnings))
