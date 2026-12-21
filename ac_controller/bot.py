"""Transport-agnostic Telegram bot command routing and phase task worker."""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable, Iterable
from typing import Any

from .client import ACState, CarrierAC, CarrierACError, RetryablePhaseError
from .executor import (
    DEFAULT_RETRY_DELAY_S,
    MAX_PHASE_RETRIES,
    DuplicateTaskError,
    PhaseRunner,
    PhaseScheduler,
    ScheduledPhase,
)
from .planner import ACCommandPlan, ACPlanner, PlannedCommand
from .telegram import TelegramError, TelegramMessenger, sanitize_outbound_text
from .validator import PlanValidationError, validate_plan

logger = logging.getLogger("ac_controller.bot")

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
    tokens: list[str]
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


class TelegramBotService:
    """Handles Telegram updates (allowlist, dedup, slash commands, plain-English planning)."""

    def __init__(
        self,
        *,
        ac: CarrierAC,
        planner: ACPlanner,
        scheduler: PhaseScheduler,
        messenger: TelegramMessenger,
        allowed_chat_ids: str | Iterable[int | str] | None = None,
        clock: Callable[[], float] = time.time,
        secrets: Iterable[str] = (),
    ) -> None:
        self.ac = ac
        self.planner = planner
        self.scheduler = scheduler
        self.messenger = messenger
        self._clock = clock
        self._extra_secrets = tuple(str(s) for s in secrets if s)
        self.allowed_chat_ids = parse_allowed_chat_ids(allowed_chat_ids)
        self._allowed_set = frozenset(self.allowed_chat_ids)
        self.primary_chat_id: int | None = self.allowed_chat_ids[0] if self.allowed_chat_ids else None

    def _known_secrets(self) -> tuple[str, ...]:
        values: list[str] = list(self._extra_secrets)
        for attr in ("device_id", "access_id", "access_secret"):
            val = getattr(self.ac, attr, "")
            if isinstance(val, str) and val.strip():
                values.append(val.strip())
        return tuple(values)

    def _reply(self, chat_id: int, text: str) -> None:
        safe = sanitize_outbound_text(text, secrets=self._known_secrets())
        self.messenger.send_message(chat_id, safe)

    def _reply_error(self, chat_id: int, context: str, exc: Exception) -> None:
        safe_detail = sanitize_outbound_text(str(exc), secrets=self._known_secrets())
        if not safe_detail or safe_detail == "[traceback omitted]":
            safe_detail = "Please check server logs for details."
        self._reply(chat_id, f"{context}: {safe_detail}")

    def handle_update(self, update: dict[str, Any]) -> dict[str, Any]:
        """Process a single Telegram Update payload."""
        update_id = update.get("update_id")
        message = update.get("message") or update.get("edited_message")
        if not isinstance(message, dict):
            logger.info("Ignoring Telegram update without message object (update_id=%s).", update_id)
            return {"status": "ignored", "reason": "no_message"}

        chat = message.get("chat") or {}
        chat_id = chat.get("id") if isinstance(chat, dict) else None
        if isinstance(chat_id, bool) or not isinstance(chat_id, int) or chat_id not in self._allowed_set:
            logger.warning(
                "Unauthorized Telegram chat ignored: chat_id=%s update_id=%s",
                chat_id,
                update_id,
            )
            return {"status": "ignored", "reason": "unauthorized"}

        text = str(message.get("text") or "").strip()
        if not text:
            logger.info("Ignoring empty/non-text message: chat_id=%s update_id=%s", chat_id, update_id)
            return {"status": "ignored", "reason": "empty_text"}

        if text.startswith("/"):
            raw_cmd = text.split()[0].split("@", 1)[0].lower()
            logger.info("Accepted slash command=%s update_id=%s chat_id=%s", raw_cmd, update_id, chat_id)
            return self._handle_slash(raw_cmd, chat_id=chat_id, update_id=update_id)

        logger.info("Accepted plain-English request update_id=%s chat_id=%s", update_id, chat_id)
        return self._handle_plain_english(text, chat_id=chat_id, update_id=update_id)

    def _handle_slash(self, cmd: str, *, chat_id: int, update_id: Any) -> dict[str, Any]:
        if cmd in ("/help", "/start"):
            self._reply(chat_id, HELP_TEXT)
            return {"status": "ok", "action": "help"}

        if cmd == "/status":
            try:
                state = self.ac.get_status()
                pending = self.scheduler.list_tasks()
                msg = format_status_message(state, pending, now_epoch_s=self._clock())
                self._reply(chat_id, msg)
                return {"status": "ok", "action": "status"}
            except Exception as exc:
                logger.error("Failed to handle /status (update_id=%s): %s", update_id, exc, exc_info=True)
                self._reply_error(chat_id, "Could not fetch AC status", exc)
                return {"status": "error", "action": "status"}

        if cmd == "/cancel":
            cleared = self.scheduler.clear_tasks()
            timer_clears: dict[str, int] = {}
            try:
                state = self.ac.get_status()
                if (state.count_on_min or 0) > 0:
                    timer_clears["count_on"] = 0
                if (state.count_off_min or 0) > 0:
                    timer_clears["count_off"] = 0
                if timer_clears:
                    self.ac.set_properties(timer_clears)
            except Exception as exc:
                logger.error("Failed to inspect/clear AC timers on /cancel: %s", exc, exc_info=True)
                self._reply(
                    chat_id,
                    f"Cancelled {cleared} queued task(s), but could not verify/clear AC hardware timers.",
                )
                return {"status": "error", "action": "cancel", "cleared_tasks": cleared}

            if timer_clears:
                timer_desc = ", ".join(f"{k}=0" for k in timer_clears)
                self._reply(
                    chat_id,
                    f"Cancelled {cleared} queued task(s) and cleared active AC timer(s): {timer_desc}.",
                )
            else:
                self._reply(
                    chat_id,
                    f"Cancelled {cleared} queued task(s). No active AC hardware timers to clear.",
                )
            return {
                "status": "ok",
                "action": "cancel",
                "cleared_tasks": cleared,
                "cleared_timers": list(timer_clears.keys()),
            }

        if cmd == "/led_off":
            try:
                self.ac.set_properties({"digit_light": False})
                self._reply(chat_id, "Display and Wi-Fi LED turned off (beeps once if it was on).")
                return {"status": "ok", "action": "led_off"}
            except Exception as exc:
                logger.error("Failed to handle /led_off (update_id=%s): %s", update_id, exc, exc_info=True)
                self._reply_error(chat_id, "Could not turn LED off", exc)
                return {"status": "error", "action": "led_off"}

        if cmd == "/off":
            plan_id = f"u{update_id}-off"
            task_name = f"u{update_id}-off-led"
            led_phase = PlannedCommand(
                phase=1,
                delay_s=2,
                params={"digit_light": False},
                note="Blank standby display/Wi-Fi LED",
            )
            led_plan = ACCommandPlan(
                status="ok",
                summary="Blank standby LED after power-off",
                commands=(led_phase,),
            )
            try:
                self.scheduler.schedule(
                    plan_id,
                    led_phase,
                    2,
                    attempt=1,
                    plan=led_plan,
                    task_name=task_name,
                )
            except DuplicateTaskError:
                logger.warning("Duplicate /off update ignored: update_id=%s task_name=%s", update_id, task_name)
                return {"status": "duplicate", "action": "off", "task_name": task_name}

            self.scheduler.clear_tasks(exclude_plan_id=plan_id)
            try:
                self.ac.set_properties({"Power": False})
            except Exception as exc:
                self.scheduler.delete_task(task_name)
                logger.error("Failed to issue Power=False on /off (update_id=%s): %s", update_id, exc, exc_info=True)
                self._reply_error(chat_id, "Could not turn AC off", exc)
                return {"status": "error", "action": "off"}

            self._reply(
                chat_id,
                "AC turned OFF. Standby LED blanking is queued in 2s.\n"
                "Note: Power-off beeps once, and blanking the LED beeps once.",
            )
            return {"status": "ok", "action": "off", "plan_id": plan_id, "task_name": task_name}

        self._reply(chat_id, f"Unknown command: {cmd}\nSend /help to see supported commands.")
        return {"status": "ok", "action": "unknown_command"}

    def _handle_plain_english(self, text: str, *, chat_id: int, update_id: Any) -> dict[str, Any]:
        state: ACState | None = None
        try:
            state = self.ac.get_status()
            if state.online is False:
                logger.warning(
                    "AC status reports online=False before planning update_id=%s; proceeding anyway.",
                    update_id,
                )
        except CarrierACError as exc:
            logger.warning(
                "Could not fetch live AC status before planning update_id=%s (%s); proceeding without state.",
                update_id,
                exc,
            )
            state = None
        except Exception as exc:
            logger.warning(
                "Unexpected error reading AC status before planning update_id=%s (%s); proceeding without state.",
                update_id,
                exc,
            )
            state = None

        try:
            plan = self.planner.plan(text, state=state)
        except Exception as exc:
            logger.error("Planner failed for update_id=%s: %s", update_id, exc, exc_info=True)
            self._reply_error(chat_id, "Could not generate AC plan", exc)
            return {"status": "error", "action": "plan"}

        if plan.status != "ok":
            logger.info("Plan non-executable for update_id=%s status=%s", update_id, plan.status)
            self._reply(chat_id, plan.summary)
            return {"status": plan.status, "action": "plan"}

        try:
            validated = validate_plan(plan, initial_state=state)
        except PlanValidationError as exc:
            logger.error(
                "Plan validation failed for update_id=%s: %s",
                update_id,
                "; ".join(exc.errors),
            )
            reasons = "\n".join(f"- {err}" for err in exc.errors)
            self._reply(chat_id, f"I could not schedule that plan safely:\n{reasons}")
            return {"status": "validation_error", "action": "plan"}

        final_plan = validated.plan
        plan_id = f"u{update_id}"
        first = final_plan.commands[0]
        task_name = f"u{update_id}-p{first.phase}"

        # Enqueue new Phase 1 BEFORE clearing older plans so retried webhooks never wipe active chains.
        try:
            self.scheduler.schedule(
                plan_id,
                first,
                first.delay_s,
                attempt=1,
                plan=final_plan,
                task_name=task_name,
            )
        except DuplicateTaskError:
            logger.warning(
                "Duplicate plain-English update ignored: update_id=%s task_name=%s",
                update_id,
                task_name,
            )
            return {"status": "duplicate", "action": "plan", "task_name": task_name}

        cleared = self.scheduler.clear_tasks(exclude_plan_id=plan_id)
        logger.info(
            "Scheduled new plan: update_id=%s plan_id=%s task_name=%s delay_s=%d cleared_old=%d",
            update_id,
            plan_id,
            task_name,
            first.delay_s,
            cleared,
        )

        lines = [f"Scheduled: {final_plan.summary}"]
        for cmd in final_plan.commands:
            lines.append(f"- Phase {cmd.phase} (+{cmd.delay_s}s): {json.dumps(cmd.params)}")
        for note in format_hardware_notes(final_plan):
            lines.append(f"Note: {note}")
        for warn in validated.warnings:
            lines.append(f"Warning: {warn}")
        self._reply(chat_id, "\n".join(lines))
        return {
            "status": "scheduled",
            "action": "plan",
            "plan_id": plan_id,
            "task_name": task_name,
            "cleared_old": cleared,
        }


class PhaseTaskWorker:
    """Executes one scheduled phase quietly on success and alerts Telegram only on permanent failure."""

    def __init__(
        self,
        *,
        ac: CarrierAC,
        scheduler: PhaseScheduler,
        messenger: TelegramMessenger,
        alert_chat_id: int | str | None,
        max_retries: int = MAX_PHASE_RETRIES,
        base_retry_delay_s: int = DEFAULT_RETRY_DELAY_S,
        check_guards: bool = True,
        secrets: Iterable[str] = (),
    ) -> None:
        self.ac = ac
        self.scheduler = scheduler
        self.messenger = messenger
        self.alert_chat_id = alert_chat_id
        self.max_retries = max(0, max_retries)
        self.base_retry_delay_s = max(0, base_retry_delay_s)
        self.check_guards = check_guards
        self._extra_secrets = tuple(str(s) for s in secrets if s)

    def _known_secrets(self) -> tuple[str, ...]:
        values: list[str] = list(self._extra_secrets)
        for attr in ("device_id", "access_id", "access_secret"):
            val = getattr(self.ac, attr, "")
            if isinstance(val, str) and val.strip():
                values.append(val.strip())
        return tuple(values)

    def _send_failure_alert(
        self,
        plan_id: str,
        phase_number: int,
        attempt: int,
        exc: Exception,
        *,
        exhausted: bool,
    ) -> None:
        if self.alert_chat_id is None:
            logger.warning(
                "No alert_chat_id configured; skipping Telegram failure alert for plan=%s phase=%d.",
                plan_id,
                phase_number,
            )
            return

        safe_err = sanitize_outbound_text(str(exc), secrets=self._known_secrets())
        if not safe_err or safe_err == "[traceback omitted]":
            safe_err = "See server logs for diagnostics."
        reason_label = (
            f"after {attempt} attempts (retries exhausted)"
            if exhausted
            else f"on attempt {attempt} (non-retryable error)"
        )
        msg = (
            f"AC scheduled phase failed permanently ({reason_label}).\n"
            f"Plan: {plan_id} | Phase: {phase_number}\n"
            f"Reason: {safe_err}"
        )
        safe_msg = sanitize_outbound_text(msg, secrets=self._known_secrets())
        try:
            self.messenger.send_message(self.alert_chat_id, safe_msg)
        except TelegramError as alert_exc:
            logger.error(
                "Failed to send Telegram failure alert for plan=%s phase=%d: %s",
                plan_id,
                phase_number,
                alert_exc,
            )
        except Exception as alert_exc:
            logger.error(
                "Unexpected error sending Telegram failure alert for plan=%s phase=%d: %s",
                plan_id,
                phase_number,
                alert_exc,
                exc_info=True,
            )

    def execute(
        self,
        payload: dict[str, Any],
        *,
        external_retries: bool = True,
    ) -> dict[str, Any]:
        """Execute one phase payload using PhaseRunner."""
        plan_id = str(payload["plan_id"])
        phase_number = int(payload["phase_number"])
        attempt = int(payload.get("attempt", 1))
        raw_plan = payload["plan"]
        plan_obj = raw_plan if isinstance(raw_plan, ACCommandPlan) else ACCommandPlan.from_dict(raw_plan)

        runner = PhaseRunner(
            self.ac,
            self.scheduler,
            max_retries=self.max_retries,
            base_retry_delay_s=self.base_retry_delay_s,
            check_guards=self.check_guards,
            raise_on_retryable=external_retries,
        )

        try:
            res = runner.run_phase(plan_id, plan_obj, phase_number=phase_number, attempt=attempt)
        except RetryablePhaseError as exc:
            retries_used = attempt - 1
            if external_retries and retries_used < self.max_retries:
                logger.warning(
                    "Phase worker returning retryable status: plan=%s phase=%d attempt=%d/%d",
                    plan_id,
                    phase_number,
                    attempt,
                    self.max_retries + 1,
                )
                return {
                    "status": "retryable",
                    "plan_id": plan_id,
                    "phase": phase_number,
                    "attempt": attempt,
                    "error": sanitize_outbound_text(str(exc), secrets=self._known_secrets()),
                }

            logger.error(
                "Phase worker permanent failure (retries exhausted): plan=%s phase=%d attempt=%d error=%s",
                plan_id,
                phase_number,
                attempt,
                exc,
            )
            self._send_failure_alert(plan_id, phase_number, attempt, exc, exhausted=True)
            return {
                "status": "failed_permanently",
                "plan_id": plan_id,
                "phase": phase_number,
                "attempt": attempt,
                "error": sanitize_outbound_text(str(exc), secrets=self._known_secrets()),
            }
        except Exception as exc:
            logger.error(
                "Phase worker permanent failure (non-retryable): plan=%s phase=%d attempt=%d error=%s",
                plan_id,
                phase_number,
                attempt,
                exc,
                exc_info=True,
            )
            self._send_failure_alert(plan_id, phase_number, attempt, exc, exhausted=False)
            return {
                "status": "failed_permanently",
                "plan_id": plan_id,
                "phase": phase_number,
                "attempt": attempt,
                "error": sanitize_outbound_text(str(exc), secrets=self._known_secrets()),
            }

        if res.status == "deferred":
            return {
                "status": "deferred",
                "plan_id": plan_id,
                "phase": phase_number,
                "attempt": attempt,
                "retry_delay_s": res.retry_delay_s,
            }

        logger.info(
            "Phase worker completed quietly: plan=%s phase=%d next_phase=%s next_delay_s=%s",
            plan_id,
            phase_number,
            res.next_phase,
            res.next_delay_s,
        )
        return {
            "status": "completed",
            "plan_id": plan_id,
            "phase": phase_number,
            "attempt": attempt,
            "next_phase": res.next_phase,
            "next_delay_s": res.next_delay_s,
        }


__all__ = [
    "HELP_TEXT",
    "PhaseTaskWorker",
    "TelegramBotService",
    "format_hardware_notes",
    "format_status_message",
    "parse_allowed_chat_ids",
]
