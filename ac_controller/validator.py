"""Hardware-aware validation for LLM-generated AC command plans."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from .client import ACState
from .dps import DP_BY_CODE
from .planner import ACCommandPlan, VALID_PLAN_STATUSES

logger = logging.getLogger("ac_controller.validator")

MIN_COUNT_OFF_MINUTES = 30
POST_ON_CL_WINDOW_SECONDS = 16
POST_WAKE_BUFFER_SECONDS = 80

_STANDBY_ALLOWED_DPS = frozenset({"Power", "digit_light", "count_on", "temp_unit", "clear_power_consum"})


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


def validate_plan(
    plan: ACCommandPlan,
    *,
    initial_state: ACState | None = None,
) -> ValidatedPlan:
    """Validate an ACCommandPlan against DP bounds, standby rules, timer exclusivity, and wake buffers."""
    errors: list[str] = []
    warnings: list[str] = []

    if plan.status not in VALID_PLAN_STATUSES:
        errors.append(f"Invalid plan status {plan.status!r}; expected one of {VALID_PLAN_STATUSES}.")
        logger.error("Plan validation failed: %s", "; ".join(errors))
        raise PlanValidationError(errors)

    if plan.status != "ok":
        if plan.commands:
            errors.append(f"Plan with status {plan.status!r} must have no commands.")
            logger.error("Plan validation failed: %s", "; ".join(errors))
            raise PlanValidationError(errors)
        logger.info("Validated non-executable plan: status=%s", plan.status)
        return ValidatedPlan(plan=plan, warnings=())

    if not plan.commands:
        errors.append("Plan with status 'ok' must contain at least one command.")
        logger.error("Plan validation failed: %s", "; ".join(errors))
        raise PlanValidationError(errors)

    # Simulated hardware state across cumulative relative delay_s timeline.
    sim_power: bool | None = initial_state.power if initial_state is not None else None
    sim_digit_light: bool | None = initial_state.digit_light if initial_state is not None else None
    active_count_off_s: int | None = (
        initial_state.count_off_min * 60
        if (initial_state is not None and initial_state.count_off_min)
        else None
    )
    active_count_on_s: int | None = (
        initial_state.count_on_min * 60
        if (initial_state is not None and initial_state.count_on_min)
        else None
    )
    last_wake_s: int | None = None
    last_wake_source: str | None = None

    prev_phase: int | None = None
    elapsed_s = 0

    for cmd in plan.commands:
        if cmd.phase < 1:
            errors.append(f"Phase {cmd.phase}: phase number must be >= 1.")
        elif prev_phase is not None and cmd.phase <= prev_phase:
            errors.append(f"Phase {cmd.phase}: phases must be strictly increasing (after {prev_phase}).")
        prev_phase = cmd.phase

        if isinstance(cmd.delay_s, bool) or not isinstance(cmd.delay_s, int) or cmd.delay_s < 0:
            errors.append(f"Phase {cmd.phase}: delay_s must be an integer >= 0, got {cmd.delay_s!r}.")
            continue

        elapsed_s += cmd.delay_s

        # Advance simulated timer completions that occurred before or at `elapsed_s`.
        if active_count_off_s is not None and elapsed_s >= active_count_off_s:
            sim_power = False
            sim_digit_light = True  # count_off expiry resets digit_light=True in firmware
            active_count_off_s = None
            last_wake_s = None
            last_wake_source = None
        if active_count_on_s is not None and elapsed_s >= active_count_on_s:
            sim_power = True
            sim_digit_light = True  # count_on wake resets digit_light=True in firmware
            last_wake_s = active_count_on_s
            last_wake_source = "count_on"
            active_count_on_s = None

        if not cmd.params:
            errors.append(f"Phase {cmd.phase}: params must contain at least one DP parameter.")
            continue

        coerced: dict[str, Any] = {}
        for key, val in cmd.params.items():
            res = _validate_dp_param(key, val, cmd.phase, errors)
            if res is not None:
                coerced[key] = res

        count_on_val = coerced.get("count_on")
        count_off_val = coerced.get("count_off")
        power_val = coerced.get("Power")

        # Determine effective power state for standby DP restriction check.
        if power_val is True:
            effective_power: bool | None = True
        elif power_val is False:
            effective_power = False
        else:
            effective_power = sim_power

        # Reject operating DPs when AC is in standby (Power=False) or arming count_on without Power=True.
        in_standby = effective_power is False or (count_on_val is not None and count_on_val > 0)
        if in_standby and power_val is not True:
            disallowed = [k for k in coerced if k not in _STANDBY_ALLOWED_DPS]
            if disallowed:
                errors.append(
                    f"Phase {cmd.phase}: operating settings {disallowed} are ignored in standby (Power=False); "
                    "send them with Power=True or in a phase after wake completes (count_on * 60 + 80s)."
                )

        # Enforce count_off >= 30 (unless clearing with 0) and timer exclusivity.
        if count_off_val is not None and 0 < count_off_val < MIN_COUNT_OFF_MINUTES:
            errors.append(
                f"Phase {cmd.phase}: count_off={count_off_val} is rejected by AC firmware "
                f"(minimum {MIN_COUNT_OFF_MINUTES} min; schedule Power=False with delay_s for shorter delays)."
            )

        if count_on_val is not None and count_on_val > 0 and count_off_val is not None and count_off_val > 0:
            errors.append(
                f"Phase {cmd.phase}: cannot set count_on and count_off simultaneously (they share one firmware timer slot)."
            )

        if count_on_val is not None and count_on_val > 0:
            if active_count_off_s is not None and elapsed_s < active_count_off_s:
                errors.append(
                    f"Phase {cmd.phase}: cannot arm count_on={count_on_val} at t={elapsed_s}s while count_off is still active until t={active_count_off_s}s."
                )
            if effective_power is True:
                errors.append(
                    f"Phase {cmd.phase}: cannot arm count_on={count_on_val} while AC power is ON."
                )

        if count_off_val is not None and count_off_val > 0:
            if active_count_on_s is not None and elapsed_s < active_count_on_s:
                errors.append(
                    f"Phase {cmd.phase}: cannot arm count_off={count_off_val} at t={elapsed_s}s while count_on is still active until t={active_count_on_s}s."
                )
            if effective_power is False:
                errors.append(
                    f"Phase {cmd.phase}: cannot arm count_off={count_off_val} while AC power is OFF."
                )

        # Enforce post-wake startup window before blanking digit_light.
        if power_val is True:
            sim_power = True
            sim_digit_light = True  # Firmware resets digit_light=True and shows "CL" for 16s
            last_wake_s = elapsed_s
            last_wake_source = "power_on"
            active_count_off_s = None
            active_count_on_s = None

        if coerced.get("digit_light") is False and last_wake_s is not None:
            required_buffer = (
                POST_WAKE_BUFFER_SECONDS if last_wake_source == "count_on" else POST_ON_CL_WINDOW_SECONDS
            )
            if elapsed_s < last_wake_s + required_buffer:
                errors.append(
                    f"Phase {cmd.phase}: digit_light=False at t={elapsed_s}s falls inside the "
                    f"{required_buffer}s post-wake 'CL' startup window after wake at t={last_wake_s}s."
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

        # Update simulated state after this phase executes.
        if power_val is False:
            sim_power = False
            sim_digit_light = True  # Power-off transition resets digit_light=True in firmware
            active_count_off_s = None
            active_count_on_s = None
            last_wake_s = None
            last_wake_source = None

        if "digit_light" in coerced and power_val is None:
            if coerced["digit_light"] is False and sim_digit_light is False:
                warn_msg = (
                    f"Phase {cmd.phase}: digit_light is already False; re-sending digit_light=False may cause an extra beep."
                )
                warnings.append(warn_msg)
                logger.warning(warn_msg)
            sim_digit_light = coerced["digit_light"]

        if count_off_val is not None:
            active_count_off_s = (elapsed_s + count_off_val * 60) if count_off_val > 0 else None
        if count_on_val is not None:
            active_count_on_s = (elapsed_s + count_on_val * 60) if count_on_val > 0 else None

    if errors:
        logger.error("Plan validation failed (%d error(s)): %s", len(errors), "; ".join(errors))
        raise PlanValidationError(errors)

    logger.info(
        "Validated AC plan: status=%s phases=%d total_delay_s=%d warnings=%d",
        plan.status,
        len(plan.commands),
        elapsed_s,
        len(warnings),
    )
    return ValidatedPlan(plan=plan, warnings=tuple(warnings))
