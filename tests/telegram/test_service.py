"""Unit tests for TelegramBotService command routing, allowlist, and deduplication."""

from __future__ import annotations

import unittest
from unittest.mock import MagicMock

from ac_controller.ac.client import CarrierACError
from ac_controller.ac.models import ACState
from ac_controller.execution.schedulers import InMemoryPhaseScheduler
from ac_controller.planning.planner import ACCommandPlan, PlannedCommand
from ac_controller.telegram.formatting import HELP_TEXT, parse_allowed_chat_ids
from ac_controller.telegram.service import TelegramBotService


class FakeMessenger:
    def __init__(self) -> None:
        self.sent: list[tuple[int | str, str]] = []

    def send_message(self, chat_id: int | str, text: str) -> dict:
        self.sent.append((chat_id, text))
        return {"ok": True, "result": {"message_id": len(self.sent)}}


class TelegramBotServiceTests(unittest.TestCase):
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
        return service, ac, planner, scheduler, messenger, clock_box

    def _msg_update(self, update_id: int, chat_id: int, text: str) -> dict:
        return {"update_id": update_id, "message": {"chat": {"id": chat_id}, "text": text}}

    def test_parse_allowed_chat_ids(self) -> None:
        self.assertEqual(parse_allowed_chat_ids("123, -456, 123,"), (123, -456))
        self.assertEqual(parse_allowed_chat_ids(""), ())

    def test_unauthorized_chat_silently_ignored(self) -> None:
        service, ac, planner, scheduler, messenger, _ = self._make_setup()
        with self.assertLogs("ac_controller.telegram.service", level="WARNING") as logs:
            res = service.handle_update(self._msg_update(1, 9999, "/status"))
        self.assertEqual(res["reason"], "unauthorized")
        self.assertEqual(messenger.sent, [])
        ac.get_status.assert_not_called()
        planner.plan.assert_not_called()
        self.assertEqual(scheduler.list_tasks(), [])
        self.assertIn("Unauthorized Telegram chat ignored", "\n".join(logs.output))

    def test_help_start_status_led_off_commands(self) -> None:
        service, ac, planner, scheduler, messenger, clock_box = self._make_setup()
        service.handle_update(self._msg_update(1, 1001, "/start"))
        service.handle_update(self._msg_update(2, 1001, "/help@MyACBot"))
        self.assertEqual(messenger.sent[0], (1001, HELP_TEXT))
        self.assertEqual(messenger.sent[1], (1001, HELP_TEXT))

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
        service, ac, _, scheduler, messenger, _ = self._make_setup()
        cmd = PlannedCommand(phase=1, delay_s=60, params={"Power": False})
        scheduler.schedule("old", cmd, 60, task_name="old-p1")

        service.handle_update(self._msg_update(10, 1001, "/cancel"))
        self.assertEqual(scheduler.list_tasks(), [])
        ac.set_properties.assert_not_called()
        self.assertIn("No active AC hardware timers", messenger.sent[0][1])

        ac.get_status.return_value = ACState(online=True, power=True, count_on_min=0, count_off_min=45)
        service.handle_update(self._msg_update(11, 1001, "/cancel"))
        ac.set_properties.assert_called_once_with({"count_off": 0})
        self.assertIn("count_off=0", messenger.sent[1][1])

    def test_off_deduplicates_before_clearing_and_never_sleeps(self) -> None:
        service, ac, _, scheduler, messenger, _ = self._make_setup()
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

        ac.set_properties.reset_mock()
        with self.assertLogs("ac_controller.telegram.service", level="WARNING") as logs:
            res2 = service.handle_update(self._msg_update(50, 1001, "/off"))
        self.assertEqual(res2["status"], "duplicate")
        ac.set_properties.assert_not_called()
        self.assertEqual([t.task_name for t in scheduler.list_tasks()], ["u50-off-led"])
        self.assertIn("Duplicate /off update ignored", "\n".join(logs.output))

    def test_plain_english_offline_warning_and_dedup_preserves_chained_phase2(self) -> None:
        service, ac, planner, scheduler, messenger, _ = self._make_setup()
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

        with self.assertLogs("ac_controller.telegram.service", level="WARNING") as warn_logs:
            res = service.handle_update(self._msg_update(77, 1001, "turn on at 25C"))
        self.assertEqual(res["status"], "scheduled")
        self.assertEqual(res["task_name"], "u77-p1")
        self.assertIn("online=False", "\n".join(warn_logs.output))
        self.assertEqual([t.task_name for t in scheduler.list_tasks()], ["u77-p1"])
        reply = messenger.sent[0][1]
        self.assertIn("Phase 1 (+0s)", reply)
        self.assertIn("Phase 2 (+16s)", reply)
        self.assertIn("beep", reply.lower())

        scheduler.pop_due_tasks()
        scheduler.schedule("u77", plan.commands[1], 16, plan=plan, task_name="u77-p2")
        with self.assertLogs("ac_controller.telegram.service", level="WARNING") as dup_logs:
            res_dup = service.handle_update(self._msg_update(77, 1001, "turn on at 25C"))
        self.assertEqual(res_dup["status"], "duplicate")
        self.assertEqual([t.task_name for t in scheduler.list_tasks()], ["u77-p2"])
        self.assertIn("Duplicate plain-English update ignored", "\n".join(dup_logs.output))

    def test_plain_english_clarification_schedules_nothing(self) -> None:
        service, _, planner, scheduler, messenger, _ = self._make_setup()
        planner.plan.return_value = ACCommandPlan(
            status="clarification_needed",
            summary="Did you mean 7 AM or 7 PM?",
            commands=(),
        )
        res = service.handle_update(self._msg_update(80, 1001, "turn on at 7"))
        self.assertEqual(res["status"], "clarification_needed")
        self.assertEqual(scheduler.list_tasks(), [])
        self.assertEqual(messenger.sent[0], (1001, "Did you mean 7 AM or 7 PM?"))

    def test_plain_english_fails_fast_on_carrier_ac_error(self) -> None:
        service, ac, planner, scheduler, messenger, _ = self._make_setup()
        existing_cmd = PlannedCommand(phase=1, delay_s=600, params={"Power": False})
        scheduler.schedule("existing", existing_cmd, 600, task_name="existing-p1")
        ac.get_status.side_effect = CarrierACError(
            "Tuya Cloud shadow properties query failed for dev-secret-999 using acc-secret-999: "
            "{'code': 28841002, 'msg': 'IoT Core service subscription has expired.'}"
        )

        with self.assertLogs("ac_controller.telegram.service", level="ERROR") as err_logs:
            res = service.handle_update(self._msg_update(81, 1001, "turn on at 25C"))

        self.assertEqual(res, {"status": "error", "action": "plan"})
        planner.plan.assert_not_called()
        self.assertEqual([t.task_name for t in scheduler.list_tasks()], ["existing-p1"])
        self.assertEqual(len(messenger.sent), 1)
        chat_id, reply = messenger.sent[0]
        self.assertEqual(chat_id, 1001)
        self.assertIn("Could not fetch AC status", reply)
        self.assertIn("28841002", reply)
        self.assertNotIn("dev-secret-999", reply)
        self.assertNotIn("acc-secret-999", reply)
        self.assertIn("28841002", "\n".join(err_logs.output))

    def test_plain_english_fails_fast_on_unexpected_status_error(self) -> None:
        service, ac, planner, scheduler, messenger, _ = self._make_setup()
        existing_cmd = PlannedCommand(phase=1, delay_s=600, params={"Power": False})
        scheduler.schedule("existing", existing_cmd, 600, task_name="existing-p1")
        ac.get_status.side_effect = RuntimeError("socket reset")

        with self.assertLogs("ac_controller.telegram.service", level="ERROR"):
            res = service.handle_update(self._msg_update(82, 1001, "turn off in 30 mins"))

        self.assertEqual(res, {"status": "error", "action": "plan"})
        planner.plan.assert_not_called()
        self.assertEqual([t.task_name for t in scheduler.list_tasks()], ["existing-p1"])
        self.assertEqual(len(messenger.sent), 1)
        self.assertIn("Could not fetch AC status", messenger.sent[0][1])
        self.assertIn("socket reset", messenger.sent[0][1])


if __name__ == "__main__":
    unittest.main()
