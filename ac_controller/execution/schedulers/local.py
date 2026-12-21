"""Local scheduler implementations (RecordingScheduler and tombstone-backed InMemoryPhaseScheduler)."""

from __future__ import annotations

import logging
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable

from ac_controller.planning.planner import ACCommandPlan, PlannedCommand

from .base import DuplicateTaskError, ScheduledPhase

logger = logging.getLogger(__name__)

DEFAULT_MAX_TOMBSTONES = 2048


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


__all__ = [
    "DEFAULT_MAX_TOMBSTONES",
    "InMemoryPhaseScheduler",
    "RecordingScheduler",
]
