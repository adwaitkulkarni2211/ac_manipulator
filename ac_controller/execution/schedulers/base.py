"""Scheduler protocol, scheduled phase payload, and duplicate-task error."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any, Protocol

from ac_controller.planning.planner import ACCommandPlan, PlannedCommand


class DuplicateTaskError(RuntimeError):
    """Raised when enqueueing a task whose deterministic task_name already exists."""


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


__all__ = [
    "DuplicateTaskError",
    "PhaseScheduler",
    "ScheduledPhase",
]
