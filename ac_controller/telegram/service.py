"""Transport-agnostic Telegram bot command routing and planning orchestration."""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable, Iterable
from typing import Any

from ac_controller.ac.client import CarrierAC, CarrierACError
from ac_controller.ac.models import ACState
from ac_controller.execution.schedulers.base import DuplicateTaskError, PhaseScheduler
from ac_controller.planning.planner import ACCommandPlan, ACPlanner, PlannedCommand
from ac_controller.planning.validator import PlanValidationError, validate_plan

from .client import TelegramMessenger
from .formatting import HELP_TEXT, format_hardware_notes, format_status_message, parse_allowed_chat_ids
from .sanitizer import collect_ac_secrets, sanitize_outbound_text

logger = logging.getLogger(__name__)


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
        return collect_ac_secrets(self.ac, self._extra_secrets)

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


__all__ = ["TelegramBotService"]
