"""Unit tests for RecordingScheduler and tombstone-backed InMemoryPhaseScheduler."""

from __future__ import annotations

import unittest

from ac_controller.execution.schedulers import (
    DuplicateTaskError,
    InMemoryPhaseScheduler,
    RecordingScheduler,
)
from ac_controller.planning.planner import ACCommandPlan, PlannedCommand


class SchedulerTests(unittest.TestCase):
    def test_in_memory_scheduler_ordering_tombstones_and_pop_due(self) -> None:
        now = [1000.0]
        scheduler = InMemoryPhaseScheduler(clock=lambda: now[0], max_tombstones=3)
        cmd1 = PlannedCommand(phase=1, delay_s=60, params={"Power": False})
        cmd2 = PlannedCommand(phase=2, delay_s=10, params={"digit_light": False})
        cmd3 = PlannedCommand(phase=1, delay_s=10, params={"Power": True})
        plan_a = ACCommandPlan(status="ok", summary="A", commands=(cmd1,))
        plan_b = ACCommandPlan(status="ok", summary="B", commands=(cmd2,))
        plan_c = ACCommandPlan(status="ok", summary="C", commands=(cmd3,))

        scheduler.schedule("plan-a", cmd1, 60, plan=plan_a, task_name="u1-p1")
        scheduler.schedule("plan-b", cmd2, 10, plan=plan_b, task_name="u2-p2")
        scheduler.schedule("plan-c", cmd3, 10, plan=plan_c, task_name="u3-p1")

        ordered = scheduler.list_tasks()
        self.assertEqual([t.task_name for t in ordered], ["u2-p2", "u3-p1", "u1-p1"])
        self.assertEqual(ordered[0].run_at_epoch_s, 1010.0)
        self.assertEqual(ordered[0].plan, plan_b)

        with self.assertLogs("ac_controller.execution.schedulers.local", level="WARNING") as dup_logs:
            with self.assertRaises(DuplicateTaskError):
                scheduler.schedule("plan-b", cmd2, 10, plan=plan_b, task_name="u2-p2")
        self.assertIn("Duplicate task rejected", "\n".join(dup_logs.output))

        now[0] = 1010.0
        due = scheduler.pop_due_tasks()
        self.assertEqual([t.task_name for t in due], ["u2-p2", "u3-p1"])

        with self.assertRaises(DuplicateTaskError):
            scheduler.schedule("plan-b", cmd2, 5, plan=plan_b, task_name="u2-p2")

        self.assertFalse(scheduler.delete_task("nonexistent"))
        scheduler.schedule("plan-d", cmd1, 5, plan=plan_a, task_name="u4-p1")
        removed = scheduler.clear_tasks(exclude_plan_id="plan-d")
        self.assertEqual(removed, 1)
        self.assertEqual([t.task_name for t in scheduler.list_tasks()], ["u4-p1"])

        scheduler.schedule("plan-a", cmd1, 5, plan=plan_a, task_name="u1-p1")
        self.assertTrue(scheduler.delete_task("u1-p1"))
        with self.assertRaises(DuplicateTaskError):
            scheduler.schedule("plan-a", cmd1, 5, plan=plan_a, task_name="u1-p1")

    def test_recording_scheduler_manage_methods(self) -> None:
        scheduler = RecordingScheduler()
        cmd = PlannedCommand(phase=1, delay_s=0, params={"Power": False})
        scheduler.schedule("p1", cmd, 0, task_name="p1-p1")
        scheduler.schedule("p2", cmd, 5, task_name="p2-p1")
        self.assertEqual(len(scheduler.list_tasks()), 2)
        self.assertEqual(scheduler.clear_tasks(exclude_plan_id="p2"), 1)
        self.assertTrue(scheduler.delete_task("p2-p1"))
        self.assertFalse(scheduler.delete_task("p2-p1"))
        self.assertEqual(scheduler.list_tasks(), [])


if __name__ == "__main__":
    unittest.main()
