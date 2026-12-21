"""Unit tests for stateless chained PhaseRunner execution, scheduling, and retries."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock, patch

from ac_controller import (
    ACCommandPlan,
    CarrierAC,
    CarrierACError,
    DeviceOfflineError,
    DuplicateTaskError,
    InMemoryPhaseScheduler,
    PendingPowerOffError,
    PendingTimerError,
    PhaseRunner,
    PlannedCommand,
    RecordingScheduler,
    RetryablePhaseError,
)
from ac_controller.cli import build_parser, main


class ExecutorTests(unittest.TestCase):
    def _make_ac(self) -> tuple[CarrierAC, MagicMock]:
        mock_cloud = MagicMock()
        mock_cloud.cloudrequest.return_value = {"success": True, "result": {}}
        ac = CarrierAC(
            device_id="dev123",
            region="in",
            access_id="id",
            access_secret="sec",
            cloud_client=mock_cloud,
        )
        return ac, mock_cloud

    def test_immediate_phase1_executes_and_chains_phase2(self) -> None:
        ac, mock_cloud = self._make_ac()
        scheduler = RecordingScheduler()
        runner = PhaseRunner(ac, scheduler)

        plan = ACCommandPlan.from_dict(
            {
                "status": "ok",
                "summary": "Turn on at 25C, blank LED after 16s",
                "commands": [
                    {"phase": 1, "delay_s": 0, "params": {"Power": True, "temp_set": 25}},
                    {"phase": 2, "delay_s": 16, "params": {"digit_light": False}},
                ],
            }
        )
        with self.assertLogs("ac_controller.executor", level="INFO") as logs:
            res = runner.start_plan(plan, plan_id="plan-1")

        self.assertEqual(res.status, "completed")
        self.assertIsNotNone(res.executed)
        assert res.executed is not None
        self.assertEqual(res.executed.phase, 1)
        self.assertEqual(res.scheduled_phase, 2)
        self.assertEqual(res.scheduled_delay_s, 16)
        self.assertEqual(mock_cloud.cloudrequest.call_count, 1)
        self.assertEqual(
            json.loads(mock_cloud.cloudrequest.call_args_list[0].kwargs["post"]["properties"]),
            {"Power": True, "temp_set": 25},
        )
        self.assertEqual(len(scheduler.scheduled), 1)
        self.assertEqual(scheduler.scheduled[0].plan_id, "plan-1")
        self.assertEqual(scheduler.scheduled[0].phase.phase, 2)
        self.assertEqual(scheduler.scheduled[0].delay_s, 16)
        self.assertEqual(scheduler.scheduled[0].attempt, 1)
        self.assertIn("scheduled phase 2 in 16s", "\n".join(logs.output))

    def test_delayed_phase1_does_not_execute_immediately(self) -> None:
        ac, mock_cloud = self._make_ac()
        scheduler = RecordingScheduler()
        runner = PhaseRunner(ac, scheduler)

        plan = ACCommandPlan.from_dict(
            {
                "status": "ok",
                "summary": "Turn off in 15m",
                "commands": [
                    {"phase": 1, "delay_s": 900, "params": {"Power": False}},
                    {"phase": 2, "delay_s": 2, "params": {"digit_light": False}},
                ],
            }
        )
        res = runner.start_plan(plan, plan_id="plan-delayed")
        self.assertEqual(res.status, "scheduled")
        self.assertIsNone(res.executed)
        self.assertEqual(res.scheduled_phase, 1)
        self.assertEqual(res.scheduled_delay_s, 900)
        self.assertEqual(mock_cloud.cloudrequest.call_count, 0)
        self.assertEqual(len(scheduler.scheduled), 1)
        self.assertEqual(scheduler.scheduled[0].phase.phase, 1)
        self.assertEqual(scheduler.scheduled[0].delay_s, 900)

    def test_clarification_needed_executes_nothing(self) -> None:
        ac, mock_cloud = self._make_ac()
        scheduler = RecordingScheduler()
        runner = PhaseRunner(ac, scheduler)

        plan = ACCommandPlan.from_dict(
            {"status": "clarification_needed", "summary": "AM or PM?", "commands": []}
        )
        res = runner.start_plan(plan, plan_id="plan-clarify")
        self.assertEqual(res.status, "clarification_needed")
        self.assertIsNone(res.executed)
        self.assertEqual(len(scheduler.scheduled), 0)
        self.assertEqual(mock_cloud.cloudrequest.call_count, 0)

    def test_stale_offline_flag_still_attempts_issue_and_chains(self) -> None:
        ac, mock_cloud = self._make_ac()
        mock_cloud.cloudrequest.side_effect = [
            {"success": True, "result": {"is_online": False}},
            {"success": True, "result": {"properties": [{"code": "Power", "value": False}]}},
            {"success": True, "result": {}},
        ]
        scheduler = RecordingScheduler()
        runner = PhaseRunner(ac, scheduler)

        plan = ACCommandPlan.from_dict(
            {
                "status": "ok",
                "summary": "Wake in 60m",
                "commands": [
                    {"phase": 1, "delay_s": 0, "params": {"count_on": 60}},
                    {"phase": 2, "delay_s": 3680, "params": {"digit_light": False}},
                ],
            }
        )
        with self.assertLogs("ac_controller.executor", level="WARNING") as logs:
            res = runner.start_plan(plan, plan_id="plan-stale-offline")

        self.assertEqual(res.status, "completed")
        self.assertEqual(mock_cloud.cloudrequest.call_count, 3)
        self.assertEqual(len(scheduler.scheduled), 1)
        self.assertEqual(scheduler.scheduled[0].phase.phase, 2)
        self.assertIn("online=False", "\n".join(logs.output))

    def test_offline_40000801_retries_up_to_3_times_then_aborts(self) -> None:
        ac, mock_cloud = self._make_ac()
        mock_cloud.cloudrequest.return_value = {
            "success": False,
            "code": 40000801,
            "msg": "device offline",
        }
        scheduler = RecordingScheduler()
        runner = PhaseRunner(ac, scheduler, max_retries=3, base_retry_delay_s=15)

        plan = ACCommandPlan.from_dict(
            {
                "status": "ok",
                "summary": "Turn on",
                "commands": [
                    {"phase": 1, "delay_s": 0, "params": {"Power": True}},
                    {"phase": 2, "delay_s": 16, "params": {"digit_light": False}},
                ],
            }
        )

        # Attempts 1, 2, 3 -> deferred with exponential retry delays 15s, 30s, 60s
        expected_delays = [15, 30, 60]
        for attempt, expected_delay in enumerate(expected_delays, start=1):
            with self.assertLogs("ac_controller.executor", level="WARNING") as logs:
                res = runner.run_phase("plan-off", plan, phase_number=1, attempt=attempt)
            self.assertEqual(res.status, "deferred")
            self.assertEqual(res.retry_delay_s, expected_delay)
            self.assertEqual(scheduler.scheduled[-1].phase.phase, 1)
            self.assertEqual(scheduler.scheduled[-1].attempt, attempt + 1)
            self.assertEqual(scheduler.scheduled[-1].delay_s, expected_delay)
            self.assertIn(f"[retry {attempt}/3]", "\n".join(logs.output))

        # Attempt 4 (initial + 3 retries exhausted) -> raises DeviceOfflineError, logs ERROR, never schedules Phase 2
        scheduled_before = len(scheduler.scheduled)
        with self.assertLogs("ac_controller.executor", level="ERROR") as err_logs:
            with self.assertRaises(DeviceOfflineError):
                runner.run_phase("plan-off", plan, phase_number=1, attempt=4)
        self.assertEqual(len(scheduler.scheduled), scheduled_before)
        self.assertIn("failed permanently after 3 retry attempt(s)", "\n".join(err_logs.output))

    def test_transient_offline_recovers_on_retry_and_chains_next_phase(self) -> None:
        ac, mock_cloud = self._make_ac()
        mock_cloud.cloudrequest.side_effect = [
            {"success": False, "code": 40000801, "msg": "device offline"},
            {"success": True, "result": {}},
        ]
        scheduler = RecordingScheduler()
        runner = PhaseRunner(ac, scheduler, max_retries=3, base_retry_delay_s=15)

        plan = ACCommandPlan.from_dict(
            {
                "status": "ok",
                "summary": "Turn on and blank LED",
                "commands": [
                    {"phase": 1, "delay_s": 0, "params": {"Power": True}},
                    {"phase": 2, "delay_s": 16, "params": {"digit_light": False}},
                ],
            }
        )

        res1 = runner.run_phase("plan-rec", plan, phase_number=1, attempt=1)
        self.assertEqual(res1.status, "deferred")
        self.assertEqual(scheduler.scheduled[0].attempt, 2)

        res2 = runner.run_phase("plan-rec", plan, phase_number=1, attempt=2)
        self.assertEqual(res2.status, "completed")
        self.assertEqual(res2.next_phase, 2)
        self.assertEqual(res2.next_delay_s, 16)
        self.assertEqual(scheduler.scheduled[-1].phase.phase, 2)
        self.assertEqual(scheduler.scheduled[-1].delay_s, 16)
        self.assertEqual(scheduler.scheduled[-1].attempt, 1)

    def test_pending_power_off_and_pending_timer_guards_defer_phase(self) -> None:
        ac, mock_cloud = self._make_ac()
        scheduler = RecordingScheduler()
        runner = PhaseRunner(ac, scheduler)

        plan = ACCommandPlan.from_dict(
            {
                "status": "ok",
                "summary": "Arm count_on then blank LED",
                "commands": [
                    {"phase": 1, "delay_s": 1800, "params": {"count_on": 60}},
                    {"phase": 2, "delay_s": 3680, "params": {"digit_light": False}},
                ],
            }
        )

        # Guard 1: AC is still Power=True before count_on
        mock_cloud.cloudrequest.side_effect = [
            {"success": True, "result": {"is_online": True}},
            {"success": True, "result": {"properties": [{"code": "Power", "value": True}]}},
        ]
        res1 = runner.run_phase("plan-guard", plan, phase_number=1, attempt=1)
        self.assertEqual(res1.status, "deferred")
        self.assertIn("powered ON", res1.error or "")
        self.assertEqual(mock_cloud.cloudrequest.call_count, 2)  # count_on was NOT sent

        # Guard 2: count_on is still > 0 before delayed digit_light=False
        mock_cloud.cloudrequest.reset_mock()
        mock_cloud.cloudrequest.side_effect = [
            {"success": True, "result": {"is_online": True}},
            {
                "success": True,
                "result": {"properties": [{"code": "Power", "value": False}, {"code": "count_on", "value": 1}]},
            },
        ]
        res2 = runner.run_phase("plan-guard", plan, phase_number=2, attempt=1)
        self.assertEqual(res2.status, "deferred")
        self.assertIn("count_on=1m", res2.error or "")
        self.assertEqual(mock_cloud.cloudrequest.call_count, 2)  # digit_light=False was NOT sent

    def test_raise_on_retryable_mode_raises_for_cloud_tasks_http_503(self) -> None:
        ac, mock_cloud = self._make_ac()
        mock_cloud.cloudrequest.return_value = {
            "success": False,
            "code": 40000801,
            "msg": "device offline",
        }
        scheduler = RecordingScheduler()
        runner = PhaseRunner(ac, scheduler, raise_on_retryable=True)
        plan = ACCommandPlan.from_dict(
            {
                "status": "ok",
                "summary": "Turn off",
                "commands": [{"phase": 1, "delay_s": 0, "params": {"Power": False}}],
            }
        )
        with self.assertRaises(RetryablePhaseError):
            runner.run_phase("plan-503", plan, phase_number=1, attempt=1)
        self.assertEqual(len(scheduler.scheduled), 0)

    def test_non_retryable_error_fails_immediately_without_scheduling(self) -> None:
        ac, mock_cloud = self._make_ac()
        mock_cloud.cloudrequest.return_value = {"success": False, "code": 50000, "msg": "bad request"}
        scheduler = RecordingScheduler()
        runner = PhaseRunner(ac, scheduler)
        plan = ACCommandPlan.from_dict(
            {
                "status": "ok",
                "summary": "Turn on",
                "commands": [
                    {"phase": 1, "delay_s": 0, "params": {"Power": True}},
                    {"phase": 2, "delay_s": 16, "params": {"digit_light": False}},
                ],
            }
        )
        with self.assertLogs("ac_controller.executor", level="ERROR"):
            with self.assertRaises(CarrierACError):
                runner.run_phase("plan-fatal", plan, phase_number=1, attempt=1)
        self.assertEqual(len(scheduler.scheduled), 0)

    def test_cli_plan_execute_and_validation_error_logging(self) -> None:
        parser = build_parser()
        args = parser.parse_args(["plan", "turn off in 30 mins", "--execute", "--json"])
        self.assertTrue(args.execute)
        self.assertTrue(args.validate)

        with self.assertRaises(SystemExit) as ctx:
            main(["plan", "turn off", "--no-validate", "--execute"])
        self.assertNotEqual(ctx.exception.code, 0)

        bad_plan = ACCommandPlan.from_dict(
            {
                "status": "ok",
                "summary": "Off in 10m",
                "commands": [{"phase": 1, "delay_s": 0, "params": {"count_off": 10}}],
            }
        )
        with patch("ac_controller.cli.ACPlanner") as mock_planner_cls:
            mock_planner_cls.return_value.plan.return_value = bad_plan
            with self.assertLogs("ac_controller.cli", level="ERROR") as logs:
                code = main(["plan", "turn off in 10 mins", "--json"])
        self.assertEqual(code, 1)
        joined = "\n".join(logs.output)
        self.assertIn('"count_off": 10', joined)
        self.assertIn("minimum 30 min", joined)

    def test_cli_plan_execute_and_run_phase(self) -> None:
        ac, mock_cloud = self._make_ac()
        plan_obj = ACCommandPlan.from_dict(
            {
                "status": "ok",
                "summary": "Turn on at 25C and blank LED",
                "commands": [
                    {"phase": 1, "delay_s": 0, "params": {"Power": True, "temp_set": 25}},
                    {"phase": 2, "delay_s": 16, "params": {"digit_light": False}},
                ],
            }
        )
        stdout_buf = io.StringIO()
        with (
            patch("ac_controller.cli.CarrierAC", return_value=ac),
            patch("ac_controller.cli.ACPlanner") as mock_planner_cls,
            redirect_stdout(stdout_buf),
        ):
            mock_planner_cls.return_value.plan.return_value = plan_obj
            code = main(["plan", "turn on at 25", "--execute", "--json"])
        self.assertEqual(code, 0)
        out = json.loads(stdout_buf.getvalue())
        self.assertEqual(out["status"], "completed")
        self.assertEqual(out["executed"]["phase"], 1)
        self.assertEqual(len(out["scheduled"]), 1)
        self.assertEqual(out["scheduled"][0]["phase"]["phase"], 2)
        self.assertEqual(out["scheduled"][0]["delay_s"], 16)

        with tempfile.TemporaryDirectory() as tmpdir:
            plan_file = Path(tmpdir) / "plan.json"
            plan_file.write_text(json.dumps(plan_obj.to_dict()), encoding="utf-8")
            mock_cloud.cloudrequest.side_effect = [
                {"success": True, "result": {"is_online": True}},
                {"success": True, "result": {"properties": [{"code": "Power", "value": True}, {"code": "count_on", "value": 0}]}},
                {"success": True, "result": {}},
            ]
            run_buf = io.StringIO()
            with patch("ac_controller.cli.CarrierAC", return_value=ac), redirect_stdout(run_buf):
                code2 = main(["run-phase", str(plan_file), "--phase", "2", "--plan-id", "p-test", "--json"])
            self.assertEqual(code2, 0)
            out2 = json.loads(run_buf.getvalue())
            self.assertEqual(out2["phase"], 2)
            self.assertEqual(out2["status"], "completed")
            self.assertEqual(out2["scheduled"], [])

    def test_error_hierarchy(self) -> None:
        self.assertTrue(issubclass(DeviceOfflineError, RetryablePhaseError))
        self.assertTrue(issubclass(PendingPowerOffError, RetryablePhaseError))
        self.assertTrue(issubclass(PendingTimerError, RetryablePhaseError))
        self.assertTrue(issubclass(RetryablePhaseError, CarrierACError))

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

        # Duplicate while pending is rejected.
        with self.assertLogs("ac_controller.executor", level="WARNING") as dup_logs:
            with self.assertRaises(DuplicateTaskError):
                scheduler.schedule("plan-b", cmd2, 10, plan=plan_b, task_name="u2-p2")
        self.assertIn("Duplicate task rejected", "\n".join(dup_logs.output))

        # Pop due tasks at t=1010 returns only u2-p2 and u3-p1 in order.
        now[0] = 1010.0
        due = scheduler.pop_due_tasks()
        self.assertEqual([t.task_name for t in due], ["u2-p2", "u3-p1"])

        # Replay of popped task is still rejected via tombstone.
        with self.assertRaises(DuplicateTaskError):
            scheduler.schedule("plan-b", cmd2, 5, plan=plan_b, task_name="u2-p2")

        # Selective clear keeps excluded plan, removes others.
        self.assertTrue(scheduler.delete_task("nonexistent") is False)
        scheduler.schedule("plan-d", cmd1, 5, plan=plan_a, task_name="u4-p1")
        removed = scheduler.clear_tasks(exclude_plan_id="plan-d")
        self.assertEqual(removed, 1)
        self.assertEqual([t.task_name for t in scheduler.list_tasks()], ["u4-p1"])

        # Tombstone eviction: u4-p1 pushed out u1-p1 (max_tombstones=3 -> u2-p2, u3-p1, u4-p1).
        scheduler.schedule("plan-a", cmd1, 5, plan=plan_a, task_name="u1-p1")
        self.assertTrue(scheduler.delete_task("u1-p1"))
        # Deleted task still tombstoned.
        with self.assertRaises(DuplicateTaskError):
            scheduler.schedule("plan-a", cmd1, 5, plan=plan_a, task_name="u1-p1")

    def test_phase_runner_forwards_self_contained_plan_and_task_names(self) -> None:
        ac, _ = self._make_ac()
        scheduler = InMemoryPhaseScheduler(clock=lambda: 500.0)
        runner = PhaseRunner(ac, scheduler)
        plan = ACCommandPlan.from_dict(
            {
                "status": "ok",
                "summary": "Turn on and blank LED",
                "commands": [
                    {"phase": 1, "delay_s": 0, "params": {"Power": True}},
                    {"phase": 2, "delay_s": 16, "params": {"digit_light": False}},
                ],
            }
        )
        res = runner.start_plan(plan, plan_id="u42")
        self.assertEqual(res.status, "completed")
        tasks = scheduler.list_tasks()
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0].task_name, "u42-p2")
        self.assertEqual(tasks[0].plan, plan)
        self.assertEqual(tasks[0].to_dict()["plan"], plan.to_dict())

        # Delayed Phase 1 also carries full plan and deterministic task name.
        delayed_plan = ACCommandPlan.from_dict(
            {
                "status": "ok",
                "summary": "Off in 5m",
                "commands": [
                    {"phase": 1, "delay_s": 300, "params": {"Power": False}},
                    {"phase": 2, "delay_s": 2, "params": {"digit_light": False}},
                ],
            }
        )
        res2 = runner.start_plan(delayed_plan, plan_id="u99")
        self.assertEqual(res2.status, "scheduled")
        task_names = [t.task_name for t in scheduler.list_tasks()]
        self.assertIn("u99-p1", task_names)
        u99 = next(t for t in scheduler.list_tasks() if t.task_name == "u99-p1")
        self.assertEqual(u99.plan, delayed_plan)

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
