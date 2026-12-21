"""FastAPI TestClient tests for /healthz, /webhook/telegram, and /tasks/run-phase."""

from __future__ import annotations

import unittest
from unittest.mock import MagicMock

from fastapi.testclient import TestClient

from ac_controller.ac import ACState, CarrierACError, DeviceOfflineError
from ac_controller.execution import InMemoryPhaseScheduler, PhaseTaskWorker
from ac_controller.planning import ACCommandPlan
from ac_controller.server import create_app
from ac_controller.telegram import TelegramBotService


class FakeMessenger:
    def __init__(self) -> None:
        self.sent: list[tuple[int | str, str]] = []

    def send_message(self, chat_id: int | str, text: str) -> dict:
        self.sent.append((chat_id, text))
        return {"ok": True, "result": {"message_id": len(self.sent)}}


class ServerTests(unittest.TestCase):
    def _make_app(self):
        ac = MagicMock()
        ac.device_id = "dev-id-secret"
        ac.access_id = "acc-id"
        ac.access_secret = "acc-sec"
        ac.get_status.return_value = ACState(online=True, power=False, digit_light=False)
        ac.set_properties.return_value = {"success": True, "result": {}}
        planner = MagicMock()
        scheduler = InMemoryPhaseScheduler(clock=lambda: 1000.0)
        messenger = FakeMessenger()
        bot_service = TelegramBotService(
            ac=ac,
            planner=planner,
            scheduler=scheduler,
            messenger=messenger,
            allowed_chat_ids="1001",
            clock=lambda: 1000.0,
            secrets=("hook-secret-123",),
        )
        phase_worker = PhaseTaskWorker(
            ac=ac,
            scheduler=scheduler,
            messenger=messenger,
            alert_chat_id=1001,
            secrets=("hook-secret-123",),
        )
        app = create_app(
            bot_service=bot_service,
            phase_worker=phase_worker,
            webhook_secret="hook-secret-123",
            scheduler=scheduler,
        )
        return TestClient(app), ac, planner, scheduler, messenger

    def test_healthz(self) -> None:
        client, *_ = self._make_app()
        resp = client.get("/healthz")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json(), {"status": "ok"})

    def test_webhook_secret_validation_and_routing(self) -> None:
        client, ac, _, _, messenger = self._make_app()
        update = {"update_id": 1, "message": {"chat": {"id": 1001}, "text": "/help"}}

        # Missing header -> 403
        with self.assertLogs("ac_controller.server", level="WARNING"):
            resp_missing = client.post("/webhook/telegram", json=update)
        self.assertEqual(resp_missing.status_code, 403)
        self.assertEqual(messenger.sent, [])

        # Wrong header -> 403
        with self.assertLogs("ac_controller.server", level="WARNING"):
            resp_wrong = client.post(
                "/webhook/telegram",
                json=update,
                headers={"X-Telegram-Bot-Api-Secret-Token": "wrong"},
            )
        self.assertEqual(resp_wrong.status_code, 403)
        self.assertEqual(messenger.sent, [])

        # Unauthorized sender with valid secret -> 200, no reply, no AC calls
        unauth = {"update_id": 2, "message": {"chat": {"id": 9999}, "text": "/status"}}
        resp_unauth = client.post(
            "/webhook/telegram",
            json=unauth,
            headers={"X-Telegram-Bot-Api-Secret-Token": "hook-secret-123"},
        )
        self.assertEqual(resp_unauth.status_code, 200)
        self.assertEqual(messenger.sent, [])
        ac.get_status.assert_not_called()

        # Valid allowlisted sender -> 200 + reply
        resp_ok = client.post(
            "/webhook/telegram",
            json=update,
            headers={"X-Telegram-Bot-Api-Secret-Token": "hook-secret-123"},
        )
        self.assertEqual(resp_ok.status_code, 200)
        self.assertEqual(resp_ok.json(), {"ok": True})
        self.assertEqual(len(messenger.sent), 1)

    def test_run_phase_http_503_retry_header_fallback_and_terminal_200(self) -> None:
        client, ac, _, scheduler, messenger = self._make_app()
        plan = ACCommandPlan.from_dict(
            {
                "status": "ok",
                "summary": "Turn on then blank LED",
                "commands": [
                    {"phase": 1, "delay_s": 0, "params": {"Power": True}},
                    {"phase": 2, "delay_s": 16, "params": {"digit_light": False}},
                ],
            }
        )
        body = {"plan_id": "u10", "phase_number": 1, "plan": plan.to_dict()}

        # Retryable failure with X-CloudTasks-TaskRetryCount=0 -> attempt=1 -> HTTP 503, no Telegram alert.
        ac.set_properties.side_effect = DeviceOfflineError("40000801 offline")
        resp_503 = client.post(
            "/tasks/run-phase",
            json=body,
            headers={"X-CloudTasks-TaskRetryCount": "0"},
        )
        self.assertEqual(resp_503.status_code, 503)
        self.assertEqual(resp_503.json()["status"], "retryable")
        self.assertEqual(resp_503.json()["attempt"], 1)
        self.assertEqual(messenger.sent, [])
        self.assertEqual(scheduler.list_tasks(), [])

        # Exhausted retry count (header=3 -> attempt=4) -> HTTP 200 terminal + ONE alert.
        resp_exhausted = client.post(
            "/tasks/run-phase",
            json=body,
            headers={"X-CloudTasks-TaskRetryCount": "3"},
        )
        self.assertEqual(resp_exhausted.status_code, 200)
        self.assertEqual(resp_exhausted.json()["status"], "failed_permanently")
        self.assertEqual(resp_exhausted.json()["attempt"], 4)
        self.assertEqual(len(messenger.sent), 1)

        # Non-retryable error with explicit attempt=1 -> HTTP 200 terminal + alert.
        ac.set_properties.side_effect = CarrierACError("fatal error")
        resp_fatal = client.post("/tasks/run-phase", json={**body, "attempt": 1})
        self.assertEqual(resp_fatal.status_code, 200)
        self.assertEqual(resp_fatal.json()["status"], "failed_permanently")
        self.assertEqual(len(messenger.sent), 2)

        # Success -> HTTP 200, quiet in Telegram, chains Phase 2.
        ac.set_properties.side_effect = None
        ac.set_properties.return_value = {"success": True, "result": {}}
        resp_ok = client.post("/tasks/run-phase", json={**body, "attempt": 1})
        self.assertEqual(resp_ok.status_code, 200)
        self.assertEqual(resp_ok.json()["status"], "completed")
        self.assertEqual(resp_ok.json()["next_phase"], 2)
        self.assertEqual(len(messenger.sent), 2)  # No new Telegram message
        self.assertEqual([t.task_name for t in scheduler.list_tasks()], ["u10-p2"])


if __name__ == "__main__":
    unittest.main()
