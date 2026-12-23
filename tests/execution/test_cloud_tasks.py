"""Offline httpx.MockTransport unit tests for CloudTasksScheduler."""

from __future__ import annotations

import base64
import json
import os
import unittest
from unittest.mock import patch

import httpx

from ac_controller import CloudTasksError, CloudTasksScheduler, DuplicateTaskError
from ac_controller.planning import ACCommandPlan, PlannedCommand


def _sample_plan() -> ACCommandPlan:
    return ACCommandPlan.from_dict(
        {
            "status": "ok",
            "summary": "Turn on then blank LED",
            "commands": [
                {"phase": 1, "delay_s": 0, "params": {"Power": True}},
                {"phase": 2, "delay_s": 16, "params": {"digit_light": False}},
            ],
        }
    )


def _encode_body(payload: dict) -> str:
    return base64.b64encode(json.dumps(payload).encode("utf-8")).decode("ascii")


class CloudTasksSchedulerTests(unittest.TestCase):
    _TOKEN = "ya29.super-secret-cloud-tasks-bearer"

    def _make_scheduler(self, handler, *, clock_val: float = 1700000000.0) -> CloudTasksScheduler:
        client = httpx.Client(transport=httpx.MockTransport(handler))
        return CloudTasksScheduler(
            project_id="ac-manipulator",
            location="asia-south1",
            queue="ac-phase-queue",
            target_url="https://ac-controller-123.asia-south1.run.app/tasks/run-phase",
            service_account_email="ac-controller-runtime@ac-manipulator.iam.gserviceaccount.com",
            token_provider=lambda: self._TOKEN,
            clock=lambda: clock_val,
            http_client=client,
        )

    def test_from_env_supports_short_and_full_queue_names(self) -> None:
        env = {
            "GCP_PROJECT_ID": "proj-1",
            "GCP_REGION": "asia-south1",
            "CLOUD_TASKS_QUEUE": "my-queue",
            "CLOUD_TASKS_TARGET_URL": "https://svc.run.app/tasks/run-phase",
            "CLOUD_TASKS_OIDC_SERVICE_ACCOUNT": "sa@proj-1.iam.gserviceaccount.com",
        }
        with patch.dict(os.environ, env, clear=True):
            sched = CloudTasksScheduler.from_env(token_provider=lambda: self._TOKEN)
        self.assertEqual(sched.queue_path, "projects/proj-1/locations/asia-south1/queues/my-queue")
        self.assertEqual(sched.oidc_audience, "https://svc.run.app/tasks/run-phase")

        env_full = {
            "CLOUD_TASKS_QUEUE": "projects/proj-2/locations/us-central1/queues/q2",
            "CLOUD_TASKS_TARGET_URL": "https://svc2.run.app/tasks/run-phase",
            "CLOUD_TASKS_OIDC_SERVICE_ACCOUNT": "sa@proj-2.iam.gserviceaccount.com",
            "CLOUD_TASKS_OIDC_AUDIENCE": "https://custom-aud",
        }
        with patch.dict(os.environ, env_full, clear=True):
            sched2 = CloudTasksScheduler.from_env(token_provider=lambda: self._TOKEN)
        self.assertEqual(sched2.queue_path, "projects/proj-2/locations/us-central1/queues/q2")
        self.assertEqual(sched2.oidc_audience, "https://custom-aud")

    def test_schedule_immediate_and_delayed_and_omits_initial_attempt(self) -> None:
        seen_bodies: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            self.assertEqual(request.method, "POST")
            self.assertEqual(request.headers.get("Authorization"), f"Bearer {self._TOKEN}")
            self.assertTrue(
                str(request.url).endswith(
                    "/v2/projects/ac-manipulator/locations/asia-south1/queues/ac-phase-queue/tasks"
                )
            )
            body = json.loads(request.content.decode("utf-8"))
            seen_bodies.append(body)
            return httpx.Response(200, json=body["task"])

        sched = self._make_scheduler(handler, clock_val=1700000000.0)
        plan = _sample_plan()

        with self.assertLogs("ac_controller.execution.schedulers.cloud_tasks", level="INFO") as logs:
            sched.schedule("p1", plan.commands[0], 0, attempt=1, plan=plan, task_name="p1-p1")
            sched.schedule("p1", plan.commands[1], 16, attempt=1, plan=plan, task_name="p1-p2")
            sched.schedule("p1", plan.commands[1], 30, attempt=2, plan=plan, task_name="p1-p2-a2")

        self.assertNotIn(self._TOKEN, "\n".join(logs.output))

        t_imm = seen_bodies[0]["task"]
        self.assertNotIn("scheduleTime", t_imm)
        imm_payload = json.loads(base64.b64decode(t_imm["httpRequest"]["body"]).decode("utf-8"))
        self.assertEqual(imm_payload["plan_id"], "p1")
        self.assertEqual(imm_payload["phase_number"], 1)
        self.assertNotIn("attempt", imm_payload)
        self.assertEqual(
            t_imm["httpRequest"]["oidcToken"],
            {
                "serviceAccountEmail": "ac-controller-runtime@ac-manipulator.iam.gserviceaccount.com",
                "audience": "https://ac-controller-123.asia-south1.run.app/tasks/run-phase",
            },
        )

        t_delay = seen_bodies[1]["task"]
        self.assertEqual(t_delay["scheduleTime"], "2023-11-14T22:13:36.000Z")
        delay_payload = json.loads(base64.b64decode(t_delay["httpRequest"]["body"]).decode("utf-8"))
        self.assertNotIn("attempt", delay_payload)

        t_retry = seen_bodies[2]["task"]
        retry_payload = json.loads(base64.b64decode(t_retry["httpRequest"]["body"]).decode("utf-8"))
        self.assertEqual(retry_payload["attempt"], 2)

    def test_schedule_duplicate_409_raises_duplicate_task_error(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(409, json={"error": {"status": "ALREADY_EXISTS"}})

        sched = self._make_scheduler(handler)
        plan = _sample_plan()
        with self.assertLogs("ac_controller.execution.schedulers.cloud_tasks", level="WARNING") as logs:
            with self.assertRaises(DuplicateTaskError):
                sched.schedule("p1", plan.commands[0], 0, plan=plan, task_name="p1-p1")
        self.assertIn("duplicate", "\n".join(logs.output).lower())
        self.assertNotIn(self._TOKEN, "\n".join(logs.output))

    def test_schedule_validates_plan_and_task_id(self) -> None:
        sched = self._make_scheduler(lambda req: httpx.Response(200, json={}))
        cmd = PlannedCommand(phase=1, delay_s=0, params={"Power": True})
        with self.assertRaises(CloudTasksError):
            sched.schedule("p1", cmd, 0, plan=None, task_name="ok-id")
        with self.assertRaises(CloudTasksError):
            sched.schedule("p1", cmd, 0, plan=_sample_plan(), task_name="bad/id spaces!")

    def test_list_tasks_paginates_orders_and_skips_malformed(self) -> None:
        plan = _sample_plan()
        qpath = "projects/ac-manipulator/locations/asia-south1/queues/ac-phase-queue"

        def handler(request: httpx.Request) -> httpx.Response:
            self.assertEqual(request.url.params.get("responseView"), "FULL")
            if not request.url.params.get("pageToken"):
                return httpx.Response(
                    200,
                    json={
                        "tasks": [
                            {
                                "name": f"{qpath}/tasks/later-task",
                                "scheduleTime": "2023-11-14T22:15:00Z",
                                "httpRequest": {
                                    "body": _encode_body(
                                        {"plan_id": "plan-b", "phase_number": 2, "plan": plan.to_dict()}
                                    )
                                },
                            },
                            {
                                "name": f"{qpath}/tasks/corrupt-task",
                                "httpRequest": {"body": "!!!not-base64!!!"},
                            },
                        ],
                        "nextPageToken": "page-2",
                    },
                )
            return httpx.Response(
                200,
                json={
                    "tasks": [
                        {
                            "name": f"{qpath}/tasks/earlier-task",
                            "createTime": "2023-11-14T22:13:00Z",
                            "httpRequest": {
                                "body": _encode_body(
                                    {"plan_id": "plan-a", "phase_number": 1, "plan": plan.to_dict()}
                                )
                            },
                        },
                        {
                            "name": f"{qpath}/tasks/missing-phase",
                            "httpRequest": {
                                "body": _encode_body(
                                    {"plan_id": "plan-c", "phase_number": 99, "plan": plan.to_dict()}
                                )
                            },
                        },
                    ]
                },
            )

        sched = self._make_scheduler(handler)
        with self.assertLogs("ac_controller.execution.schedulers.cloud_tasks", level="WARNING") as logs:
            tasks = sched.list_tasks()
        self.assertEqual([t.task_name for t in tasks], ["earlier-task", "later-task"])
        self.assertEqual([t.plan_id for t in tasks], ["plan-a", "plan-b"])
        self.assertLess(tasks[0].run_at_epoch_s, tasks[1].run_at_epoch_s)
        self.assertIn("Skipping Cloud Task", "\n".join(logs.output))

    def test_delete_and_clear_tasks_handle_404_and_exclude_plan(self) -> None:
        plan = _sample_plan()
        qpath = "projects/ac-manipulator/locations/asia-south1/queues/ac-phase-queue"
        deleted_urls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "GET":
                return httpx.Response(
                    200,
                    json={
                        "tasks": [
                            {
                                "name": f"{qpath}/tasks/keep-1",
                                "httpRequest": {
                                    "body": _encode_body(
                                        {"plan_id": "keep-plan", "phase_number": 2, "plan": plan.to_dict()}
                                    )
                                },
                            },
                            {
                                "name": f"{qpath}/tasks/drop-1",
                                "httpRequest": {
                                    "body": _encode_body(
                                        {"plan_id": "old-plan", "phase_number": 2, "plan": plan.to_dict()}
                                    )
                                },
                            },
                            {
                                "name": f"{qpath}/tasks/drop-gone",
                                "httpRequest": {
                                    "body": _encode_body(
                                        {"plan_id": "old-plan", "phase_number": 1, "plan": plan.to_dict()}
                                    )
                                },
                            },
                        ]
                    },
                )
            if request.method == "DELETE":
                url = str(request.url)
                deleted_urls.append(url)
                if url.endswith("/drop-gone"):
                    return httpx.Response(404, json={"error": {"status": "NOT_FOUND"}})
                return httpx.Response(200, json={})
            return httpx.Response(400)

        sched = self._make_scheduler(handler)
        with self.assertLogs("ac_controller.execution.schedulers.cloud_tasks", level="WARNING") as logs:
            removed = sched.clear_tasks(exclude_plan_id="keep-plan")
        self.assertEqual(removed, 1)
        self.assertEqual(len(deleted_urls), 2)
        self.assertTrue(any(u.endswith("/drop-1") for u in deleted_urls))
        self.assertTrue(any(u.endswith("/drop-gone") for u in deleted_urls))
        self.assertFalse(any(u.endswith("/keep-1") for u in deleted_urls))
        self.assertIn("already absent", "\n".join(logs.output))

    def test_api_failure_logs_error_and_redacts_bearer_token(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                500,
                text=f"Internal failure echoing Bearer {self._TOKEN} and {self._TOKEN}",
            )

        sched = self._make_scheduler(handler)
        with self.assertLogs("ac_controller.execution.schedulers.cloud_tasks", level="ERROR") as logs:
            with self.assertRaises(CloudTasksError) as ctx:
                sched.list_tasks()
        err_text = str(ctx.exception)
        log_text = "\n".join(logs.output)
        self.assertIn("500", err_text)
        self.assertIn("list_tasks", log_text)
        self.assertNotIn(self._TOKEN, err_text)
        self.assertNotIn(self._TOKEN, log_text)
        self.assertIn("[REDACTED]", err_text)


if __name__ == "__main__":
    unittest.main()
