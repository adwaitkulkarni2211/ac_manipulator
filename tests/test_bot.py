"""Unit tests for TelegramBotService, PhaseTaskWorker, and local-bot polling dispatch."""

from __future__ import annotations

import unittest
from unittest.mock import MagicMock

from ac_controller import (
    ACCommandPlan,
    ACState,
    CarrierACError,
    DeviceOfflineError,
    InMemoryPhaseScheduler,
    PlannedCommand,
)
from ac_controller.bot import (
    HELP_TEXT,
    PhaseTaskWorker,
    TelegramBotService,
    parse_allowed_chat_ids,
)


class FakeMessenger:
    def __init__(self) -> None:
        self.sent: list[tuple[int | str, str]] = []

    def send_message(self, chat_id: int | str, text: str) -> dict:
        self.sent.append((chat_id, text))
        return {"ok": True, "result": {"message_id": len(self.sent)}}


class BotServiceTests(unittest.TestCase):
    def _make_setup(self, *, now: list[float] | None = None):
        clock_box = now if now is not None else [1000.0]
        ac = MagicMock()
        ac.device_id = "dev-secret-999"
        ac.access_id = "acc-id-999"
        ac.access_secret = "acc-secret-999"
        ac.get_status.return_value = ACState(
            online=True,
            power=True,
            temp_set=24,
            temp_current=28,
            mode="cold",
            fan_speed="2",
            digit_light=False,
            count_on_min=0,
            count_off_min=0,
        )
        ac.set_properties.return_value = {"success": True, "result": {}}
        planner = MagicMock()
        scheduler = InMemoryPhaseScheduler(clock=lambda: clock_box[0])
        messenger = FakeMessenger()
        service = TelegramBotService(
            ac=ac,
            planner=planner,
            scheduler=scheduler,
            messenger=messenger,
            allowed_chat_ids="1001, 2002",
            clock=lambda: clock_box[0],
            secrets=("bot-tok-xyz",),
        )
        worker = PhaseTaskWorker(
            ac=ac,
            scheduler=scheduler,
            messenger=messenger,
            alert_chat_id=service.primary_chat_id,
            secrets=("bot-tok-xyz",),
        )
        return service, worker, ac, planner, scheduler, messenger, clock_box

    def _msg_update(self, update_id: int, chat_id: int, text: str) -> dict:
        return {"update_id": update_id, "message": {"chat": {"id": chat_id}, "text": text}}

    def test_parse_allowed_chat_ids(self) -> None:
        self.assertEqual(parse_allowed_chat_ids("123, -456, 123,"), (123, -456))
        self.assertEqual(parse_allowed_chat_ids(""), ())

    def test_unauthorized_chat_silently_ignored(self) -> None:
        service, _, ac, planner, scheduler, messenger, _ = self._make_setup()
        with self.assertLogs("ac_controller.bot", level="WARNING") as logs:
            res = service.handle_update(self._msg_update(1, 9999, "/status"))
        self.assertEqual(res["reason"], "unauthorized")
        self.assertEqual(messenger.sent, [])
        ac.get_status.assert_not_called()
        planner.plan.assert_not_called()
        self.assertEqual(scheduler.list_tasks(), [])
        self.assertIn("Unauthorized Telegram chat ignored", "\n".join(logs.output))

    def test_help_start_status_led_off_commands(self) -> None:
        service, _, ac, planner, scheduler, messenger, clock_box = self._make_setup()
        service.handle_update(self._msg_update(1, 1001, "/start"))
        service.handle_update(self._msg_update(2, 1001, "/help@MyACBot"))
        self.assertEqual(messenger.sent[0], (1001, HELP_TEXT))
        self.assertEqual(messenger.sent[1], (1001, HELP_TEXT))

        # Queue a task so /status shows next scheduled task.
        cmd = PlannedCommand(phase=2, delay_s=30, params={"digit_light": False})
        plan = ACCommandPlan(status="ok", summary="Blank", commands=(cmd,))
        scheduler.schedule("u10", cmd, 30, plan=plan, task_name="u10-p2")
        clock_box[0] = 1005.0
        service.handle_update(self._msg_update(3, 1001, "/status"))
        status_text = messenger.sent[2][1]
        self.assertIn("AC Status: ON (online=True)", status_text)
        self.assertIn("24C target | 28C room", status_text)
        self.assertIn("count_on=0m | count_off=0m", status_text)
        self.assertIn("u10 phase 2 in 25s", status_text)

        service.handle_update(self._msg_update(4, 2002, "/led_off"))
        ac.set_properties.assert_called_with({"digit_light": False})
        self.assertIn("LED turned off", messenger.sent[3][1])
        planner.plan.assert_not_called()

    def test_cancel_clears_tasks_and_only_nonzero_hardware_timers(self) -> None:
        service, _, ac, _, scheduler, messenger, _ = self._make_setup()
        cmd = PlannedCommand(phase=1, delay_s=60, params={"Power": False})
        scheduler.schedule("old", cmd, 60, task_name="old-p1")

        # When timers are zero, do NOT send count_on=0 / count_off=0 (avoid beeps).
        service.handle_update(self._msg_update(10, 1001, "/cancel"))
        self.assertEqual(scheduler.list_tasks(), [])
        ac.set_properties.assert_not_called()
        self.assertIn("No active AC hardware timers", messenger.sent[0][1])

        # When count_off > 0, clear only count_off.
        ac.get_status.return_value = ACState(online=True, power=True, count_on_min=0, count_off_min=45)
        service.handle_update(self._msg_update(11, 1001, "/cancel"))
        ac.set_properties.assert_called_once_with({"count_off": 0})
        self.assertIn("count_off=0", messenger.sent[1][1])

    def test_off_deduplicates_before_clearing_and_never_sleeps(self) -> None:
        service, _, ac, _, scheduler, messenger, _ = self._make_setup()
        old_cmd = PlannedCommand(phase=2, delay_s=16, params={"digit_light": False})
        scheduler.schedule("prior", old_cmd, 16, task_name="prior-p2")

        res1 = service.handle_update(self._msg_update(50, 1001, "/off"))
        self.assertEqual(res1["status"], "ok")
        ac.set_properties.assert_called_once_with({"Power": False})
        tasks = scheduler.list_tasks()
        self.assertEqual([t.task_name for t in tasks], ["u50-off-led"])
        self.assertEqual(tasks[0].delay_s, 2)
        self.assertEqual(tasks[0].phase.params, {"digit_light": False})
        self.assertIn("queued in 2s", messenger.sent[0][1])

        # Simulate webhook retry after /off already ran -> must NOT wipe queue or double-toggle AC.
        ac.set_properties.reset_mock()
        with self.assertLogs("ac_controller.bot", level="WARNING") as logs:
            res2 = service.handle_update(self._msg_update(50, 1001, "/off"))
        self.assertEqual(res2["status"], "duplicate")
        ac.set_properties.assert_not_called()
        self.assertEqual([t.task_name for t in scheduler.list_tasks()], ["u50-off-led"])
        self.assertIn("Duplicate /off update ignored", "\n".join(logs.output))

    def test_plain_english_offline_warning_and_dedup_preserves_chained_phase2(self) -> None:
        service, _, ac, planner, scheduler, messenger, _ = self._make_setup()
        ac.get_status.return_value = ACState(online=False, power=False, digit_light=False)
        plan = ACCommandPlan.from_dict(
            {
                "status": "ok",
                "summary": "Turn on at 25C and blank display after 16s",
                "commands": [
                    {"phase": 1, "delay_s": 0, "params": {"Power": True, "temp_set": 25}},
                    {"phase": 2, "delay_s": 16, "params": {"digit_light": False}},
                ],
            }
        )
        planner.plan.return_value = plan
        old_cmd = PlannedCommand(phase=1, delay_s=600, params={"Power": False})
        scheduler.schedule("stale", old_cmd, 600, task_name="stale-p1")

        with self.assertLogs("ac_controller.bot", level="WARNING") as warn_logs:
            res = service.handle_update(self._msg_update(77, 1001, "turn on at 25C"))
        self.assertEqual(res["status"], "scheduled")
        self.assertEqual(res["task_name"], "u77-p1")
        self.assertIn("online=False", "\n".join(warn_logs.output))
        self.assertEqual([t.task_name for t in scheduler.list_tasks()], ["u77-p1"])
        reply = messenger.sent[0][1]
        self.assertIn("Phase 1 (+0s)", reply)
        self.assertIn("Phase 2 (+16s)", reply)
        self.assertIn("beep", reply.lower())

        # Simulate Phase 1 ran and chained Phase 2 (u77-p2), then Telegram retries update 77.
        scheduler.pop_due_tasks()
        scheduler.schedule("u77", plan.commands[1], 16, plan=plan, task_name="u77-p2")
        with self.assertLogs("ac_controller.bot", level="WARNING") as dup_logs:
            res_dup = service.handle_update(self._msg_update(77, 1001, "turn on at 25C"))
        self.assertEqual(res_dup["status"], "duplicate")
        self.assertEqual([t.task_name for t in scheduler.list_tasks()], ["u77-p2"])
        self.assertIn("Duplicate plain-English update ignored", "\n".join(dup_logs.output))

    def test_plain_english_clarification_schedules_nothing(self) -> None:
        service, _, _, planner, scheduler, messenger, _ = self._make_setup()
        planner.plan.return_value = ACCommandPlan(
            status="clarification_needed",
            summary="Did you mean 7 AM or 7 PM?",
            commands=(),
        )
        res = service.handle_update(self._msg_update(80, 1001, "turn on at 7"))
        self.assertEqual(res["status"], "clarification_needed")
        self.assertEqual(scheduler.list_tasks(), [])
        self.assertEqual(messenger.sent[0], (1001, "Did you mean 7 AM or 7 PM?"))

    def test_phase_worker_quiet_success_retryable_and_sanitized_failure_alert(self) -> None:
        _, worker, ac, _, scheduler, messenger, _ = self._make_setup()
        plan = ACCommandPlan.from_dict(
            {
                "status": "ok",
                "summary": "Power on then blank LED",
                "commands": [
                    {"phase": 1, "delay_s": 0, "params": {"Power": True}},
                    {"phase": 2, "delay_s": 16, "params": {"digit_light": False}},
                ],
            }
        )
        # 1. Success stays completely silent in Telegram and chains Phase 2.
        res_ok = worker.execute(
            {"plan_id": "u1", "phase_number": 1, "plan": plan.to_dict(), "attempt": 1},
            external_retries=True,
        )
        self.assertEqual(res_ok["status"], "completed")
        self.assertEqual(res_ok["next_phase"], 2)
        self.assertEqual(messenger.sent, [])
        self.assertEqual([t.task_name for t in scheduler.list_tasks()], ["u1-p2"])

        # 2. Retryable failure on attempt 1 returns retryable and sends NO Telegram message.
        ac.set_properties.side_effect = DeviceOfflineError("40000801 offline")
        with self.assertLogs("ac_controller.bot", level="WARNING"):
            res_retry = worker.execute(
                {"plan_id": "u1", "phase_number": 1, "plan": plan.to_dict(), "attempt": 1},
                external_retries=True,
            )
        self.assertEqual(res_retry["status"], "retryable")
        self.assertEqual(messenger.sent, [])

        # 3. Retry exhaustion (attempt 4) sends ONE sanitized failure alert.
        ac.set_properties.side_effect = DeviceOfflineError(
            "40000801 offline for dev-secret-999 token=bot-tok-xyz"
        )
        with self.assertLogs("ac_controller.bot", level="ERROR"):
            res_perm = worker.execute(
                {"plan_id": "u1", "phase_number": 1, "plan": plan.to_dict(), "attempt": 4},
                external_retries=True,
            )
        self.assertEqual(res_perm["status"], "failed_permanently")
        self.assertEqual(len(messenger.sent), 1)
        alert_text = messenger.sent[0][1]
        self.assertNotIn("dev-secret-999", alert_text)
        self.assertNotIn("bot-tok-xyz", alert_text)
        self.assertIn("failed permanently", alert_text.lower())

        # 4. Non-retryable error with secret/traceback also scrubbed.
        ac.set_properties.side_effect = CarrierACError(
            "boom acc-secret-999\nTraceback (most recent call last):\n  File \"x.py\", line 1\n"
        )
        with self.assertLogs("ac_controller.bot", level="ERROR"):
            res_fatal = worker.execute(
                {"plan_id": "u2", "phase_number": 1, "plan": plan.to_dict(), "attempt": 1},
                external_retries=True,
            )
        self.assertEqual(res_fatal["status"], "failed_permanently")
        self.assertEqual(len(messenger.sent), 2)
        self.assertNotIn("acc-secret-999", messenger.sent[1][1])
        self.assertNotIn("x.py", messenger.sent[1][1])

    def test_phase_worker_internal_retries_for_local_bot(self) -> None:
        _, worker, ac, _, scheduler, messenger, _ = self._make_setup()
        plan = ACCommandPlan.from_dict(
            {
                "status": "ok",
                "summary": "Turn off",
                "commands": [{"phase": 1, "delay_s": 0, "params": {"Power": False}}],
            }
        )
        ac.set_properties.side_effect = DeviceOfflineError("40000801 offline")
        res = worker.execute(
            {"plan_id": "u5", "phase_number": 1, "plan": plan.to_dict(), "attempt": 1},
            external_retries=False,
        )
        self.assertEqual(res["status"], "deferred")
        self.assertEqual(res["retry_delay_s"], 15)
        self.assertEqual(messenger.sent, [])
        self.assertEqual([t.task_name for t in scheduler.list_tasks()], ["u5-p1-a2"])

    def test_cli_local_bot_polling_and_dispatch(self) -> None:
        from ac_controller.cli import build_parser, poll_and_dispatch_once

        parser = build_parser()
        args = parser.parse_args(["local-bot", "--poll-timeout", "5", "--delete-webhook"])
        self.assertEqual(args.poll_timeout, 5)
        self.assertTrue(args.delete_webhook)

        clock_box = [1000.0]
        service, worker, ac, planner, scheduler, messenger, _ = self._make_setup(now=clock_box)
        plan = ACCommandPlan.from_dict(
            {
                "status": "ok",
                "summary": "Turn off now and blank LED after 2s",
                "commands": [
                    {"phase": 1, "delay_s": 0, "params": {"Power": False}},
                    {"phase": 2, "delay_s": 2, "params": {"digit_light": False}},
                ],
            }
        )
        planner.plan.return_value = plan

        tg_client = MagicMock()
        tg_client.get_updates.return_value = [
            {"update_id": 100, "message": {"chat": {"id": 1001}, "text": "turn off now"}}
        ]

        # Cycle 1: polls update 100, schedules Phase 1 (+0s), executes Phase 1 immediately (due now), chains Phase 2 (+2s).
        next_offset = poll_and_dispatch_once(
            tg_client,
            service,
            worker,
            scheduler,
            offset=None,
            poll_timeout=2,
        )
        self.assertEqual(next_offset, 101)
        ac.set_properties.assert_called_once_with({"Power": False})
        self.assertEqual([t.task_name for t in scheduler.list_tasks()], ["u100-p2"])
        self.assertEqual(len(messenger.sent), 1)  # Initial acknowledgment only; Phase 1 stayed quiet!

        # Cycle 2: advance clock by 2s, no new Telegram updates -> executes Phase 2 quietly.
        tg_client.get_updates.return_value = []
        ac.set_properties.reset_mock()
        clock_box[0] = 1002.0
        next_offset_2 = poll_and_dispatch_once(
            tg_client,
            service,
            worker,
            scheduler,
            offset=next_offset,
            poll_timeout=2,
        )
        self.assertEqual(next_offset_2, 101)
        ac.set_properties.assert_called_once_with({"digit_light": False})
        self.assertEqual(scheduler.list_tasks(), [])
        self.assertEqual(len(messenger.sent), 1)  # Quiet background execution!


if __name__ == "__main__":
    unittest.main()
