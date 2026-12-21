"""Background phase worker with quiet success and sanitized failure-only alerts."""

from __future__ import annotations

import logging
from collections.abc import Iterable
from typing import Any

from ac_controller.ac.client import CarrierAC, RetryablePhaseError
from ac_controller.planning.planner import ACCommandPlan
from ac_controller.telegram.client import TelegramError, TelegramMessenger
from ac_controller.telegram.sanitizer import collect_ac_secrets, sanitize_outbound_text

from .runner import DEFAULT_RETRY_DELAY_S, MAX_PHASE_RETRIES, PhaseRunner
from .schedulers.base import PhaseScheduler

logger = logging.getLogger(__name__)


class PhaseTaskWorker:
    """Executes one scheduled phase quietly on success and alerts only on permanent failure."""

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
        return collect_ac_secrets(self.ac, self._extra_secrets)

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


__all__ = ["PhaseTaskWorker"]
