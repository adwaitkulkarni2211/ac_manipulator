"""FastAPI TestClient tests for /health, /webhook/telegram, and /tasks/run-phase."""

from __future__ import annotations

import logging
import os
import unittest
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

from ac_controller.ac import ACState, CarrierACError, DeviceOfflineError
from ac_controller.execution import CloudTasksScheduler, InMemoryPhaseScheduler, PhaseTaskWorker
from ac_controller.logging_config import CloudJsonFormatter
from ac_controller.planning import ACCommandPlan
from ac_controller.server import OIDCTaskVerifier, build_default_scheduler, create_app
from ac_controller.telegram import TelegramBotService


class FakeMessenger:
    def __init__(self) -> None:
        self.sent: list[tuple[int | str, str]] = []

    def send_message(self, chat_id: int | str, text: str) -> dict:
        self.sent.append((chat_id, text))
        return {"ok": True, "result": {"message_id": len(self.sent)}}


class ServerTests(unittest.TestCase):
    def _make_app(self, *, task_auth_verifier=None):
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
            task_auth_verifier=task_auth_verifier,
        )
        return TestClient(app), ac, planner, scheduler, messenger

    def test_health(self) -> None:
        client, *_ = self._make_app()
        resp = client.get("/health")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json(), {"status": "ok"})
        # Cloud Run GFE reserves /*z paths; confirm /healthz is no longer exposed.
        self.assertEqual(client.get("/healthz").status_code, 404)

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

    def test_run_phase_oidc_verifier_rejects_bad_auth_and_accepts_valid(self) -> None:
        raw_token = "eyJhbGciOiJSUzI1NiJ9.secret-jwt-payload.sig"
        expected_sa = "ac-controller-runtime@ac-manipulator.iam.gserviceaccount.com"
        expected_aud = "https://ac-controller-123.asia-south1.run.app/tasks/run-phase"

        def fake_verify(token: str, audience: str) -> dict:
            if audience != expected_aud or token != raw_token:
                raise ValueError("bad token")
            return {
                "iss": "https://accounts.google.com",
                "email": expected_sa,
                "email_verified": True,
            }

        verifier = OIDCTaskVerifier(
            audience=expected_aud,
            service_account_email=expected_sa,
            token_verifier=fake_verify,
        )
        client, ac, _, scheduler, _ = self._make_app(task_auth_verifier=verifier)
        plan = ACCommandPlan.from_dict(
            {
                "status": "ok",
                "summary": "Turn on",
                "commands": [{"phase": 1, "delay_s": 0, "params": {"Power": True}}],
            }
        )
        body = {"plan_id": "oidc-1", "phase_number": 1, "plan": plan.to_dict()}

        # Missing header -> 401
        with self.assertLogs("ac_controller.server", level="WARNING") as logs_missing:
            r_missing = client.post("/tasks/run-phase", json=body)
        self.assertEqual(r_missing.status_code, 401)
        ac.set_properties.assert_not_called()
        self.assertIn("Authorization Bearer", "\n".join(logs_missing.output))

        # Invalid token -> 401 (raw token redacted from logs)
        with self.assertLogs("ac_controller.server", level="WARNING") as logs_bad:
            r_bad = client.post(
                "/tasks/run-phase",
                json=body,
                headers={"Authorization": "Bearer wrong-secret-token"},
            )
        self.assertEqual(r_bad.status_code, 401)
        self.assertNotIn("wrong-secret-token", "\n".join(logs_bad.output))
        ac.set_properties.assert_not_called()

        # Wrong service account -> 403
        wrong_sa_verifier = OIDCTaskVerifier(
            audience=expected_aud,
            service_account_email=expected_sa,
            token_verifier=lambda tok, aud: {
                "iss": "https://accounts.google.com",
                "email": "attacker@evil.iam.gserviceaccount.com",
                "email_verified": True,
            },
        )
        client_wrong_sa, ac2, *_ = self._make_app(task_auth_verifier=wrong_sa_verifier)
        with self.assertLogs("ac_controller.server", level="WARNING") as logs_sa:
            r_sa = client_wrong_sa.post(
                "/tasks/run-phase",
                json=body,
                headers={"Authorization": f"Bearer {raw_token}"},
            )
        self.assertEqual(r_sa.status_code, 403)
        self.assertIn("unauthorized OIDC service account", "\n".join(logs_sa.output))
        ac2.set_properties.assert_not_called()

        # Unverified email -> 403
        unverified_verifier = OIDCTaskVerifier(
            audience=expected_aud,
            service_account_email=expected_sa,
            token_verifier=lambda tok, aud: {
                "iss": "https://accounts.google.com",
                "email": expected_sa,
                "email_verified": False,
            },
        )
        client_unverified, ac3, *_ = self._make_app(task_auth_verifier=unverified_verifier)
        with self.assertLogs("ac_controller.server", level="WARNING"):
            r_unv = client_unverified.post(
                "/tasks/run-phase",
                json=body,
                headers={"Authorization": f"Bearer {raw_token}"},
            )
        self.assertEqual(r_unv.status_code, 403)
        ac3.set_properties.assert_not_called()

        # Valid OIDC token -> 200 and executes phase
        with self.assertLogs("ac_controller.server", level="INFO") as logs_ok:
            r_ok = client.post(
                "/tasks/run-phase",
                json=body,
                headers={"Authorization": f"Bearer {raw_token}"},
            )
        self.assertEqual(r_ok.status_code, 200)
        self.assertEqual(r_ok.json()["status"], "completed")
        ac.set_properties.assert_called_once_with({"Power": True})
        self.assertNotIn(raw_token, "\n".join(logs_ok.output))
        self.assertEqual(scheduler.list_tasks(), [])

    def test_run_phase_fails_closed_when_k_service_set_without_oidc_env(self) -> None:
        client, ac, *_ = self._make_app()
        with patch.dict(
            os.environ,
            {
                "K_SERVICE": "ac-controller",
                "CLOUD_TASKS_OIDC_SERVICE_ACCOUNT": "",
                "CLOUD_TASKS_OIDC_AUDIENCE": "",
                "CLOUD_TASKS_TARGET_URL": "",
            },
            clear=False,
        ):
            with self.assertLogs("ac_controller.server", level="ERROR") as logs:
                resp = client.post(
                    "/tasks/run-phase",
                    json={"plan_id": "x", "phase_number": 1, "plan": {}},
                )
        self.assertEqual(resp.status_code, 500)
        self.assertIn("Fail-closed", "\n".join(logs.output))
        ac.set_properties.assert_not_called()

    def test_build_default_scheduler_selection(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            with self.assertLogs("ac_controller.server", level="INFO") as logs_local:
                sched_local = build_default_scheduler()
        self.assertIsInstance(sched_local, InMemoryPhaseScheduler)
        self.assertIn("InMemoryPhaseScheduler", "\n".join(logs_local.output))

        cloud_env = {
            "GCP_PROJECT_ID": "ac-manipulator",
            "GCP_REGION": "asia-south1",
            "CLOUD_TASKS_QUEUE": "ac-phase-queue",
            "CLOUD_TASKS_TARGET_URL": "https://ac.run.app/tasks/run-phase",
            "CLOUD_TASKS_OIDC_SERVICE_ACCOUNT": "sa@ac-manipulator.iam.gserviceaccount.com",
        }
        with patch.dict(os.environ, cloud_env, clear=True):
            with self.assertLogs("ac_controller.server", level="INFO") as logs_cloud:
                sched_cloud = build_default_scheduler()
        self.assertIsInstance(sched_cloud, CloudTasksScheduler)
        self.assertIn("CloudTasksScheduler", "\n".join(logs_cloud.output))

    def test_create_app_configures_json_logging_idempotently(self) -> None:
        pkg_logger = logging.getLogger("ac_controller")
        pkg_logger.handlers.clear()
        pkg_logger.setLevel(logging.NOTSET)

        self._make_app()
        self._make_app()

        self.assertEqual(pkg_logger.level, logging.INFO)
        json_handlers = [h for h in pkg_logger.handlers if isinstance(h.formatter, CloudJsonFormatter)]
        self.assertEqual(len(json_handlers), 1)


if __name__ == "__main__":
    unittest.main()
