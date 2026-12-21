"""Stateless chained phase execution and retryable deferral for CarrierAC."""

from __future__ import annotations

import logging
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from typing import Any, Protocol

from .client import CarrierAC, CarrierACError, DeviceOfflineError, RetryablePhaseError
from .planner import ACCommandPlan, PlannedCommand
from .validator import ValidatedPlan, validate_plan

logger = logging.getLogger("ac_controller.executor")

MAX_PHASE_RETRIES = 3
DEFAULT_RETRY_DELAY_S = 15
DEFAULT_MAX_TOMBSTONES = 2048


class DuplicateTaskError(RuntimeError):
    """Raised when enqueueing a task whose deterministic task_name already exists."""


class PendingPowerOffError(RetryablePhaseError):
    """Raised when count_on is blocked because the AC is still powered ON."""


class PendingTimerError(RetryablePhaseError):
    """Raised when a post-wake command runs while count_on is still counting down on the MCU."""


@dataclass(frozen=True)
class ScheduledPhase:
    """In-memory representation of a scheduled phase task."""

    plan_id: str
    phase: PlannedCommand
    delay_s: int
    attempt: int = 1
    plan: ACCommandPlan | None = None
    task_name: str = ""
    run_at_epoch_s: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "plan_id": self.plan_id,
            "phase": asdict(self.phase),
            "delay_s": self.delay_s,
            "attempt": self.attempt,
            "plan": self.plan.to_dict() if self.plan is not None else None,
            "task_name": self.task_name,
            "run_at_epoch_s": self.run_at_epoch_s,
        }


class PhaseScheduler(Protocol):
    """Scheduler interface for enqueuing and managing future phases (local queue or Cloud Tasks)."""

    def schedule(
        self,
        plan_id: str,
        phase: PlannedCommand,
        delay_s: int,
        attempt: int = 1,
        *,
        plan: ACCommandPlan | None = None,
        task_name: str | None = None,
    ) -> None:
        """Enqueue `phase` for `plan_id` to run after `delay_s` seconds."""
        ...

    def list_tasks(self) -> list[ScheduledPhase]:
        """Return pending scheduled tasks ordered by scheduled execution time."""
        ...

    def delete_task(self, task_name: str) -> bool:
        """Delete a single pending task by `task_name`. Returns True if deleted."""
        ...

    def clear_tasks(self, *, exclude_plan_id: str | None = None) -> int:
        """Delete pending tasks (optionally keeping tasks matching `exclude_plan_id`)."""
        ...


class RecordingScheduler:
    """In-memory PhaseScheduler that records scheduled phases for CLI dry/step output and tests."""

    def __init__(self) -> None:
        self.scheduled: list[ScheduledPhase] = []

    def schedule(
        self,
        plan_id: str,
        phase: PlannedCommand,
        delay_s: int,
        attempt: int = 1,
        *,
        plan: ACCommandPlan | None = None,
        task_name: str | None = None,
    ) -> None:
        effective_name = (task_name or "").strip()
        entry = ScheduledPhase(
            plan_id=plan_id,
            phase=phase,
            delay_s=delay_s,
            attempt=attempt,
            plan=plan,
            task_name=effective_name,
        )
        self.scheduled.append(entry)
        logger.info(
            "Recorded scheduled task: task_name=%s plan_id=%s phase=%d delay_s=%d attempt=%d",
            effective_name or "-",
            plan_id,
            phase.phase,
            delay_s,
            attempt,
        )

    def list_tasks(self) -> list[ScheduledPhase]:
        return list(self.scheduled)

    def delete_task(self, task_name: str) -> bool:
        before = len(self.scheduled)
        self.scheduled = [item for item in self.scheduled if item.task_name != task_name]
        removed = before - len(self.scheduled)
        if removed:
            logger.info("Deleted %d recorded task(s) matching task_name=%s", removed, task_name)
        return removed > 0

    def clear_tasks(self, *, exclude_plan_id: str | None = None) -> int:
        before = len(self.scheduled)
        if exclude_plan_id is None:
            self.scheduled = []
        else:
            self.scheduled = [item for item in self.scheduled if item.plan_id == exclude_plan_id]
        removed = before - len(self.scheduled)
        logger.info(
            "Cleared %d recorded task(s) (exclude_plan_id=%s)",
            removed,
            exclude_plan_id or "-",
        )
        return removed


class InMemoryPhaseScheduler:
    """Thread-safe local PhaseScheduler with Cloud Tasks-style tombstone deduplication."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.time,
        max_tombstones: int = DEFAULT_MAX_TOMBSTONES,
    ) -> None:
        self._clock = clock
        self._max_tombstones = max(0, max_tombstones)
        self._lock = threading.Lock()
        self._seq = 0
        self._pending: dict[str, tuple[int, ScheduledPhase]] = {}
        self._tombstones: OrderedDict[str, None] = OrderedDict()

    def _record_tombstone_locked(self, task_name: str) -> None:
        if self._max_tombstones == 0:
            return
        self._tombstones[task_name] = None
        self._tombstones.move_to_end(task_name)
        while len(self._tombstones) > self._max_tombstones:
            self._tombstones.popitem(last=False)

    def schedule(
        self,
        plan_id: str,
        phase: PlannedCommand,
        delay_s: int,
        attempt: int = 1,
        *,
        plan: ACCommandPlan | None = None,
        task_name: str | None = None,
    ) -> None:
        effective_name = (task_name or "").strip() or (
            f"{plan_id}-p{phase.phase}-a{attempt}-{uuid.uuid4().hex[:8]}"
        )
        now = float(self._clock())
        run_at = now + max(0, delay_s)
        entry = ScheduledPhase(
            plan_id=plan_id,
            phase=phase,
            delay_s=delay_s,
            attempt=attempt,
            plan=plan,
            task_name=effective_name,
            run_at_epoch_s=run_at,
        )

        with self._lock:
            if effective_name in self._pending or effective_name in self._tombstones:
                logger.warning(
                    "Duplicate task rejected: task_name=%s plan_id=%s phase=%d attempt=%d",
                    effective_name,
                    plan_id,
                    phase.phase,
                    attempt,
                )
                raise DuplicateTaskError(
                    f"Task {effective_name!r} already exists or was recently processed."
                )
            self._seq += 1
            self._pending[effective_name] = (self._seq, entry)
            self._record_tombstone_locked(effective_name)

        logger.info(
            "Enqueued task: task_name=%s plan_id=%s phase=%d delay_s=%d attempt=%d run_at=%.2f",
            effective_name,
            plan_id,
            phase.phase,
            delay_s,
            attempt,
            run_at,
        )

    def _sorted_pending_locked(self) -> list[tuple[int, ScheduledPhase]]:
        return sorted(
            self._pending.values(),
            key=lambda pair: (pair[1].run_at_epoch_s if pair[1].run_at_epoch_s is not None else 0.0, pair[0]),
        )

    def list_tasks(self) -> list[ScheduledPhase]:
        with self._lock:
            return [entry for _, entry in self._sorted_pending_locked()]

    def delete_task(self, task_name: str) -> bool:
        with self._lock:
            removed = self._pending.pop(task_name, None)
        if removed is not None:
            logger.info(
                "Deleted pending task: task_name=%s plan_id=%s phase=%d",
                task_name,
                removed[1].plan_id,
                removed[1].phase.phase,
            )
            return True
        return False

    def clear_tasks(self, *, exclude_plan_id: str | None = None) -> int:
        removed_names: list[str] = []
        with self._lock:
            for name, (_, entry) in list(self._pending.items()):
                if exclude_plan_id is None or entry.plan_id != exclude_plan_id:
                    del self._pending[name]
                    removed_names.append(name)
        logger.info(
            "Cleared %d pending task(s) (exclude_plan_id=%s): %s",
            len(removed_names),
            exclude_plan_id or "-",
            removed_names,
        )
        return len(removed_names)

    def pop_due_tasks(self, *, now_epoch_s: float | None = None) -> list[ScheduledPhase]:
        cutoff = float(now_epoch_s if now_epoch_s is not None else self._clock())
        due: list[ScheduledPhase] = []
        with self._lock:
            for _, entry in self._sorted_pending_locked():
                run_at = entry.run_at_epoch_s if entry.run_at_epoch_s is not None else 0.0
                if run_at <= cutoff:
                    del self._pending[entry.task_name]
                    due.append(entry)
        if due:
            logger.info(
                "Popped %d due task(s): %s",
                len(due),
                [item.task_name for item in due],
            )
        return due


@dataclass(frozen=True)
class PhaseExecutionResult:
    """Result from running one phase via PhaseRunner.run_phase."""

    plan_id: str
    phase: int
    status: str  # "completed" or "deferred"
    params: dict[str, Any] = field(default_factory=dict)
    response: dict[str, Any] = field(default_factory=dict)
    next_phase: int | None = None
    next_delay_s: int | None = None
    attempt: int = 1
    retry_delay_s: int | None = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class PlanStartResult:
    """Result from starting a validated plan via PhaseRunner.start_plan."""

    plan_id: str
    status: str  # "completed", "deferred", "scheduled", "clarification_needed", "unsupported"
    summary: str
    executed: PhaseExecutionResult | None = None
    scheduled_phase: int | None = None
    scheduled_delay_s: int | None = None
    warnings: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "plan_id": self.plan_id,
            "status": self.status,
            "summary": self.summary,
            "executed": self.executed.to_dict() if self.executed is not None else None,
            "scheduled_phase": self.scheduled_phase,
            "scheduled_delay_s": self.scheduled_delay_s,
            "warnings": list(self.warnings),
        }


class PhaseRunner:
    """Executes one validated phase at a time and chains the next phase via PhaseScheduler."""

    def __init__(
        self,
        ac: CarrierAC,
        scheduler: PhaseScheduler,
        *,
        max_retries: int = MAX_PHASE_RETRIES,
        base_retry_delay_s: int = DEFAULT_RETRY_DELAY_S,
        check_guards: bool = True,
        raise_on_retryable: bool = False,
    ) -> None:
        self.ac = ac
        self.scheduler = scheduler
        self.max_retries = max(0, max_retries)
        self.base_retry_delay_s = max(0, base_retry_delay_s)
        self.check_guards = check_guards
        self.raise_on_retryable = raise_on_retryable

    def start_plan(
        self,
        plan_or_validated: ValidatedPlan | ACCommandPlan,
        *,
        plan_id: str | None = None,
    ) -> PlanStartResult:
        """Validate (if needed) and start a plan: run Phase 1 if delay_s==0, else schedule it."""
        validated = (
            plan_or_validated
            if isinstance(plan_or_validated, ValidatedPlan)
            else validate_plan(plan_or_validated)
        )
        plan = validated.plan
        active_plan_id = plan_id or uuid.uuid4().hex[:12]

        if plan.status != "ok":
            logger.info("Plan %s non-executable (status=%s); nothing started.", active_plan_id, plan.status)
            return PlanStartResult(
                plan_id=active_plan_id,
                status=plan.status,
                summary=plan.summary,
                warnings=validated.warnings,
            )

        first = plan.commands[0]
        if first.delay_s > 0:
            task_name = f"{active_plan_id}-p{first.phase}"
            self.scheduler.schedule(
                active_plan_id,
                first,
                first.delay_s,
                attempt=1,
                plan=plan,
                task_name=task_name,
            )
            logger.info(
                "Plan %s deferred Phase %d to scheduler with delay_s=%d (task_name=%s).",
                active_plan_id,
                first.phase,
                first.delay_s,
                task_name,
            )
            return PlanStartResult(
                plan_id=active_plan_id,
                status="scheduled",
                summary=plan.summary,
                scheduled_phase=first.phase,
                scheduled_delay_s=first.delay_s,
                warnings=validated.warnings,
            )

        exec_res = self.run_phase(active_plan_id, plan, phase_number=first.phase, attempt=1)
        return PlanStartResult(
            plan_id=active_plan_id,
            status=exec_res.status,
            summary=plan.summary,
            executed=exec_res,
            scheduled_phase=exec_res.next_phase,
            scheduled_delay_s=exec_res.next_delay_s,
            warnings=validated.warnings,
        )

    def run_phase(
        self,
        plan_id: str,
        plan_or_validated: ValidatedPlan | ACCommandPlan,
        *,
        phase_number: int,
        attempt: int = 1,
    ) -> PhaseExecutionResult:
        """Execute a single phase and chain the next phase (if any) only on success."""
        if attempt < 1:
            raise ValueError(f"attempt must be >= 1, got {attempt}")

        plan = (
            plan_or_validated.plan
            if isinstance(plan_or_validated, ValidatedPlan)
            else plan_or_validated
        )

        target_idx: int | None = None
        target_cmd: PlannedCommand | None = None
        for idx, cmd in enumerate(plan.commands):
            if cmd.phase == phase_number:
                target_idx = idx
                target_cmd = cmd
                break

        if target_idx is None or target_cmd is None:
            logger.error("Plan %s does not contain phase %d.", plan_id, phase_number)
            raise KeyError(f"Plan {plan_id!r} has no phase {phase_number}.")

        logger.info(
            "Executing plan=%s phase=%d attempt=%d params=%s",
            plan_id,
            target_cmd.phase,
            attempt,
            target_cmd.params,
        )

        try:
            self._enforce_live_guards(plan_id, target_cmd)
            resp = self.ac.set_properties(dict(target_cmd.params))
        except RetryablePhaseError as exc:
            retries_used = attempt - 1
            if retries_used < self.max_retries:
                retry_delay = self.base_retry_delay_s * (2 ** retries_used)
                logger.warning(
                    "Plan %s phase %d deferred (%s) [retry %d/%d]; scheduling retry in %ds.",
                    plan_id,
                    target_cmd.phase,
                    exc,
                    retries_used + 1,
                    self.max_retries,
                    retry_delay,
                )
                if self.raise_on_retryable:
                    raise
                retry_task_name = f"{plan_id}-p{target_cmd.phase}-a{attempt + 1}"
                self.scheduler.schedule(
                    plan_id,
                    target_cmd,
                    retry_delay,
                    attempt=attempt + 1,
                    plan=plan,
                    task_name=retry_task_name,
                )
                return PhaseExecutionResult(
                    plan_id=plan_id,
                    phase=target_cmd.phase,
                    status="deferred",
                    params=dict(target_cmd.params),
                    attempt=attempt,
                    retry_delay_s=retry_delay,
                    error=str(exc),
                )
            logger.error(
                "Plan %s phase %d failed permanently after %d retry attempt(s): %s",
                plan_id,
                target_cmd.phase,
                self.max_retries,
                exc,
            )
            raise
        except CarrierACError as exc:
            logger.error(
                "Plan %s phase %d failed with non-retryable error: %s",
                plan_id,
                target_cmd.phase,
                exc,
            )
            raise

        next_phase_num: int | None = None
        next_delay_s: int | None = None
        if target_idx + 1 < len(plan.commands):
            next_cmd = plan.commands[target_idx + 1]
            next_task_name = f"{plan_id}-p{next_cmd.phase}"
            self.scheduler.schedule(
                plan_id,
                next_cmd,
                next_cmd.delay_s,
                attempt=1,
                plan=plan,
                task_name=next_task_name,
            )
            next_phase_num = next_cmd.phase
            next_delay_s = next_cmd.delay_s
            logger.info(
                "Plan %s phase %d succeeded; scheduled phase %d in %ds.",
                plan_id,
                target_cmd.phase,
                next_cmd.phase,
                next_cmd.delay_s,
            )
        else:
            logger.info("Plan %s phase %d succeeded; all phases complete.", plan_id, target_cmd.phase)

        return PhaseExecutionResult(
            plan_id=plan_id,
            phase=target_cmd.phase,
            status="completed",
            params=dict(target_cmd.params),
            response=resp,
            next_phase=next_phase_num,
            next_delay_s=next_delay_s,
            attempt=attempt,
        )

    def _enforce_live_guards(self, plan_id: str, cmd: PlannedCommand) -> None:
        if not self.check_guards:
            return

        count_on_val = cmd.params.get("count_on")
        need_power_off_check = (
            isinstance(count_on_val, int)
            and not isinstance(count_on_val, bool)
            and count_on_val > 0
        )
        need_wake_done_check = cmd.delay_s > 0 and cmd.params.get("digit_light") is False
        if not (need_power_off_check or need_wake_done_check):
            return

        state = self.ac.get_status()
        if state.online is False:
            logger.warning(
                "Plan %s phase %d: AC status reports online=False; attempting wake/command issue anyway.",
                plan_id,
                cmd.phase,
            )
        if need_power_off_check and state.power is True:
            raise PendingPowerOffError(
                "AC is still powered ON; refusing to arm count_on so an active count_off timer is not wiped."
            )
        if need_wake_done_check and (state.count_on_min or 0) > 0:
            raise PendingTimerError(
                f"AC wake timer is still active (count_on={state.count_on_min}m); deferring digit_light=False."
            )


__all__ = [
    "DEFAULT_MAX_TOMBSTONES",
    "DEFAULT_RETRY_DELAY_S",
    "DeviceOfflineError",
    "DuplicateTaskError",
    "InMemoryPhaseScheduler",
    "MAX_PHASE_RETRIES",
    "PendingPowerOffError",
    "PendingTimerError",
    "PhaseExecutionResult",
    "PhaseRunner",
    "PhaseScheduler",
    "PlanStartResult",
    "RecordingScheduler",
    "RetryablePhaseError",
    "ScheduledPhase",
]
