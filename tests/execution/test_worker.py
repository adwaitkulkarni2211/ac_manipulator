"""Unit tests for PhaseTaskWorker quiet success, retry signaling, and failure alerts."""

from __future__ import annotations

import unittest
from unittest.mock import MagicMock

from ac_controller.ac import CarrierACError, DeviceOfflineError
from ac_controller.execution.schedulers import InMemoryPhaseScheduler
from ac_controller.execution.worker import PhaseTaskWorker
from ac_controller.planning.planner import ACCommandPlan


class FakeMessenger:
    def __init__(self) -> None:
        self.sent: list[tuple[int | str, str]] = []

    def send_message(self, chat_id: int | str, text: str) -> dict:
        self.sent.append((chat_id, text))
        return {"ok": True, "result": {"message_id": len(self.sent)}}


class PhaseTaskWorkerTests(unittest.TestCase):
    def _make_worker(self):
        ac = MagicMock()
        ac.device_id = "dev-secret-999"
        ac.access_id = "acc-id-999"
        ac.access_secret = "acc-secret-999"
        ac.set_properties.return_value = {"success": True, "result": {}}
        scheduler = InMemoryPhaseScheduler(clock=lambda: 1000.0)
        messenger = FakeMessenger()
        worker = PhaseTaskWorker(
            ac=ac,
            scheduler=scheduler,
            messenger=messenger,
            alert_chat_id=1001,
            secrets=("bot-tok-xyz",),
        )
        return worker, ac, scheduler, messenger

    def test_phase_worker_quiet_success_retryable_and_sanitized_failure_alert(self) -> None:
        worker, ac, scheduler, messenger = self._make_worker()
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

        res_ok = worker.execute(
            {"plan_id": "u1", "phase_number": 1, "plan": plan.to_dict(), "attempt": 1},
            external_retries=True,
        )
        self.assertEqual(res_ok["status"], "completed")
        self.assertEqual(res_ok["next_phase"], 2)
        self.assertEqual(messenger.sent, [])
        self.assertEqual([t.task_name for t in scheduler.list_tasks()], ["u1-p2"])

        ac.set_properties.side_effect = DeviceOfflineError("40000801 offline")
        with self.assertLogs("ac_controller.execution.worker", level="WARNING"):
            res_retry = worker.execute(
                {"plan_id": "u1", "phase_number": 1, "plan": plan.to_dict(), "attempt": 1},
                external_retries=True,
            )
        self.assertEqual(res_retry["status"], "retryable")
        self.assertEqual(messenger.sent, [])

        ac.set_properties.side_effect = DeviceOfflineError(
            "40000801 offline for dev-secret-999 token=bot-tok-xyz"
        )
        with self.assertLogs("ac_controller.execution.worker", level="ERROR"):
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

        ac.set_properties.side_effect = CarrierACError(
            'boom acc-secret-999\nTraceback (most recent call last):\n  File "x.py", line 1\n'
        )
        with self.assertLogs("ac_controller.execution.worker", level="ERROR"):
            res_fatal = worker.execute(
                {"plan_id": "u2", "phase_number": 1, "plan": plan.to_dict(), "attempt": 1},
                external_retries=True,
            )
        self.assertEqual(res_fatal["status"], "failed_permanently")
        self.assertEqual(len(messenger.sent), 2)
        self.assertNotIn("acc-secret-999", messenger.sent[1][1])
        self.assertNotIn("x.py", messenger.sent[1][1])

    def test_phase_worker_internal_retries_for_local_bot(self) -> None:
        worker, ac, scheduler, messenger = self._make_worker()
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


if __name__ == "__main__":
    unittest.main()
