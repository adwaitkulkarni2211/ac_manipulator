"""GCP Cloud Tasks v2 REST scheduler implementing PhaseScheduler via lightweight httpx calls."""

from __future__ import annotations

import base64
import json
import logging
import os
import re
import time
import uuid
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote

import httpx

from ac_controller.gcp_auth import GCPAuthError, TokenProvider, get_gcp_access_token
from ac_controller.planning.planner import ACCommandPlan, PlannedCommand

from .base import DuplicateTaskError, ScheduledPhase

logger = logging.getLogger(__name__)

DEFAULT_CLOUD_TASKS_API_BASE = "https://cloudtasks.googleapis.com/v2"

_TASK_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,500}$")
_QUEUE_PATH_RE = re.compile(r"^projects/([^/]+)/locations/([^/]+)/queues/([^/]+)$")
_BEARER_RE = re.compile(r"(Bearer\s+)[A-Za-z0-9._~+/=-]+", re.IGNORECASE)
_REDACTED = "[REDACTED]"


class CloudTasksError(RuntimeError):
    """Raised when Cloud Tasks configuration or API requests fail."""


def _redact_text(text: str, token: str = "") -> str:
    scrubbed = _BEARER_RE.sub(rf"\1{_REDACTED}", str(text or ""))
    cleaned = token.strip()
    if cleaned:
        scrubbed = scrubbed.replace(cleaned, _REDACTED)
    return scrubbed


def _format_rfc3339(epoch_s: float) -> str:
    dt = datetime.fromtimestamp(float(epoch_s), tz=timezone.utc)
    return dt.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _parse_rfc3339(value: str | None) -> float | None:
    if not value or not isinstance(value, str):
        return None
    normalized = value.strip()
    if not normalized:
        return None
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _parse_queue_path(raw: str) -> tuple[str, str, str] | None:
    match = _QUEUE_PATH_RE.match(raw.strip())
    if not match:
        return None
    return match.group(1), match.group(2), match.group(3)


class CloudTasksScheduler:
    """PhaseScheduler backed by Google Cloud Tasks v2 REST API with OIDC authentication."""

    def __init__(
        self,
        *,
        project_id: str,
        location: str,
        queue: str,
        target_url: str,
        service_account_email: str,
        oidc_audience: str | None = None,
        api_base: str = DEFAULT_CLOUD_TASKS_API_BASE,
        token_provider: TokenProvider | None = None,
        clock: Callable[[], float] = time.time,
        timeout_s: float = 10.0,
        http_client: httpx.Client | None = None,
    ) -> None:
        self.project_id = project_id.strip()
        self.location = location.strip()
        self.queue = queue.strip()
        self.target_url = target_url.strip()
        self.service_account_email = service_account_email.strip()
        self.oidc_audience = (oidc_audience or self.target_url).strip()
        self.api_base = api_base.rstrip("/")
        self.timeout_s = max(1.0, float(timeout_s))
        self._clock = clock
        self._http_client = http_client
        self._token_provider = token_provider or (
            lambda: get_gcp_access_token(http_client=self._http_client)
        )

        missing = [
            name
            for name, val in (
                ("project_id", self.project_id),
                ("location", self.location),
                ("queue", self.queue),
                ("target_url", self.target_url),
                ("service_account_email", self.service_account_email),
            )
            if not val
        ]
        if missing:
            raise CloudTasksError(f"CloudTasksScheduler missing required setting(s): {', '.join(missing)}.")
        if not self.target_url.startswith(("https://", "http://")):
            raise CloudTasksError(f"Invalid Cloud Tasks target_url {self.target_url!r}; expected HTTP(S) URL.")

    @classmethod
    def from_env(
        cls,
        *,
        http_client: httpx.Client | None = None,
        token_provider: TokenProvider | None = None,
        clock: Callable[[], float] = time.time,
        timeout_s: float = 10.0,
    ) -> CloudTasksScheduler:
        """Build a CloudTasksScheduler from standard Cloud Tasks / GCP environment variables."""
        raw_queue = os.getenv("CLOUD_TASKS_QUEUE", "").strip()
        parsed_queue = _parse_queue_path(raw_queue) if raw_queue else None

        project_id = (
            os.getenv("CLOUD_TASKS_PROJECT_ID")
            or os.getenv("GCP_PROJECT_ID")
            or (parsed_queue[0] if parsed_queue else "")
        ).strip()
        location = (
            os.getenv("CLOUD_TASKS_LOCATION")
            or os.getenv("GCP_REGION")
            or (parsed_queue[1] if parsed_queue else "")
        ).strip()
        queue = (parsed_queue[2] if parsed_queue else raw_queue).strip()
        target_url = os.getenv("CLOUD_TASKS_TARGET_URL", "").strip()
        service_account_email = os.getenv("CLOUD_TASKS_OIDC_SERVICE_ACCOUNT", "").strip()
        oidc_audience = (os.getenv("CLOUD_TASKS_OIDC_AUDIENCE") or target_url).strip()

        return cls(
            project_id=project_id,
            location=location,
            queue=queue,
            target_url=target_url,
            service_account_email=service_account_email,
            oidc_audience=oidc_audience,
            http_client=http_client,
            token_provider=token_provider,
            clock=clock,
            timeout_s=timeout_s,
        )

    @property
    def queue_path(self) -> str:
        """Full Cloud Tasks queue resource name."""
        return f"projects/{self.project_id}/locations/{self.location}/queues/{self.queue}"

    def _normalize_task_id(self, task_name: str) -> str:
        prefix = f"{self.queue_path}/tasks/"
        cleaned = task_name.strip()
        short_id = cleaned[len(prefix) :] if cleaned.startswith(prefix) else cleaned
        if not _TASK_ID_RE.match(short_id):
            raise CloudTasksError(
                f"Invalid Cloud Tasks task ID {task_name!r}; expected [A-Za-z0-9_-]{{1,500}}."
            )
        return short_id

    def _full_task_name(self, short_id: str) -> str:
        return f"{self.queue_path}/tasks/{short_id}"

    def _get_token(self, operation: str) -> str:
        try:
            token = str(self._token_provider() or "").strip()
        except GCPAuthError as exc:
            logger.error("Cloud Tasks %s failed to acquire OAuth token: %s", operation, exc)
            raise CloudTasksError(f"Cloud Tasks {operation} auth failed: {exc}") from exc
        if not token:
            logger.error("Cloud Tasks %s received empty OAuth token.", operation)
            raise CloudTasksError(f"Cloud Tasks {operation} received empty OAuth token.")
        return token

    def _request(
        self,
        method: str,
        path: str,
        *,
        operation: str,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        allow_statuses: tuple[int, ...] = (),
    ) -> httpx.Response:
        token = self._get_token(operation)
        url = f"{self.api_base}/{path.lstrip('/')}"
        headers = {"Authorization": f"Bearer {token}"}
        try:
            if self._http_client is not None:
                resp = self._http_client.request(
                    method,
                    url,
                    headers=headers,
                    params=params,
                    json=json_body,
                    timeout=self.timeout_s,
                )
            else:
                with httpx.Client(timeout=self.timeout_s) as client:
                    resp = client.request(
                        method,
                        url,
                        headers=headers,
                        params=params,
                        json=json_body,
                    )
        except httpx.HTTPError as exc:
            safe_err = _redact_text(str(exc), token)
            logger.error("Cloud Tasks %s request error: %s", operation, safe_err)
            raise CloudTasksError(f"Cloud Tasks {operation} request failed: {safe_err}") from None

        if resp.status_code in allow_statuses or 200 <= resp.status_code < 300:
            return resp

        safe_body = _redact_text(resp.text[:300], token)
        logger.error(
            "Cloud Tasks %s failed with HTTP %d: %s",
            operation,
            resp.status_code,
            safe_body,
        )
        raise CloudTasksError(
            f"Cloud Tasks {operation} failed (HTTP {resp.status_code}): {safe_body}"
        )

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
        """Create an OIDC-authenticated Cloud Task for executing `phase` after `delay_s` seconds."""
        if plan is None:
            raise CloudTasksError("CloudTasksScheduler.schedule requires a self-contained plan payload.")
        if attempt < 1:
            raise ValueError(f"attempt must be >= 1, got {attempt}")

        raw_name = (task_name or "").strip() or (
            f"{plan_id}-p{phase.phase}-a{attempt}-{uuid.uuid4().hex[:8]}"
        )
        short_id = self._normalize_task_id(raw_name)
        full_name = self._full_task_name(short_id)

        # Omit attempt==1 so Cloud Tasks retries driven by X-CloudTasks-TaskRetryCount map cleanly to 1..4.
        payload: dict[str, Any] = {
            "plan_id": plan_id,
            "phase_number": phase.phase,
            "plan": plan.to_dict(),
        }
        if attempt > 1:
            payload["attempt"] = attempt

        encoded_body = base64.b64encode(
            json.dumps(payload, separators=(",", ":")).encode("utf-8")
        ).decode("ascii")

        task_resource: dict[str, Any] = {
            "name": full_name,
            "httpRequest": {
                "httpMethod": "POST",
                "url": self.target_url,
                "headers": {"Content-Type": "application/json"},
                "body": encoded_body,
                "oidcToken": {
                    "serviceAccountEmail": self.service_account_email,
                    "audience": self.oidc_audience,
                },
            },
        }
        effective_delay_s = max(0, int(delay_s))
        if effective_delay_s > 0:
            task_resource["scheduleTime"] = _format_rfc3339(float(self._clock()) + effective_delay_s)

        resp = self._request(
            "POST",
            f"{self.queue_path}/tasks",
            operation="create_task",
            json_body={"task": task_resource},
            allow_statuses=(409,),
        )
        if resp.status_code == 409:
            logger.warning(
                "Cloud Tasks rejected duplicate task: task_name=%s plan_id=%s phase=%d attempt=%d",
                short_id,
                plan_id,
                phase.phase,
                attempt,
            )
            raise DuplicateTaskError(
                f"Cloud Task {short_id!r} already exists or was recently tombstoned."
            )

        logger.info(
            "Created Cloud Task: task_name=%s plan_id=%s phase=%d delay_s=%d attempt=%d",
            short_id,
            plan_id,
            phase.phase,
            effective_delay_s,
            attempt,
        )

    def _decode_task(self, raw_task: dict[str, Any]) -> ScheduledPhase | None:
        raw_name = str(raw_task.get("name", "")).strip()
        short_id = raw_name.rsplit("/tasks/", 1)[-1] if "/tasks/" in raw_name else raw_name
        http_req = raw_task.get("httpRequest")
        if not isinstance(http_req, dict):
            logger.warning("Skipping Cloud Task %r: missing httpRequest object.", short_id or raw_name)
            return None

        encoded_body = http_req.get("body", "")
        if not isinstance(encoded_body, str) or not encoded_body.strip():
            logger.warning("Skipping Cloud Task %r: missing httpRequest.body.", short_id or raw_name)
            return None

        try:
            decoded = json.loads(base64.b64decode(encoded_body).decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            logger.warning("Skipping Cloud Task %r: invalid base64/JSON body (%s).", short_id, exc)
            return None

        if not isinstance(decoded, dict):
            logger.warning("Skipping Cloud Task %r: decoded payload is not an object.", short_id)
            return None

        plan_id = decoded.get("plan_id")
        phase_number = decoded.get("phase_number")
        plan_dict = decoded.get("plan")
        if not isinstance(plan_id, str) or not isinstance(phase_number, int) or not isinstance(plan_dict, dict):
            logger.warning("Skipping Cloud Task %r: missing required payload fields.", short_id)
            return None

        try:
            plan = ACCommandPlan.from_dict(plan_dict)
        except (KeyError, TypeError, ValueError) as exc:
            logger.warning("Skipping Cloud Task %r: invalid plan payload (%s).", short_id, exc)
            return None

        phase_cmd = next((cmd for cmd in plan.commands if cmd.phase == phase_number), None)
        if phase_cmd is None:
            logger.warning(
                "Skipping Cloud Task %r: phase %d not found in plan %r.",
                short_id,
                phase_number,
                plan_id,
            )
            return None

        attempt_raw = decoded.get("attempt", 1)
        attempt = attempt_raw if isinstance(attempt_raw, int) and attempt_raw >= 1 else 1
        run_at = _parse_rfc3339(raw_task.get("scheduleTime")) or _parse_rfc3339(raw_task.get("createTime"))

        return ScheduledPhase(
            plan_id=plan_id,
            phase=phase_cmd,
            delay_s=phase_cmd.delay_s,
            attempt=attempt,
            plan=plan,
            task_name=short_id,
            run_at_epoch_s=run_at,
        )

    def list_tasks(self) -> list[ScheduledPhase]:
        """List pending Cloud Tasks ordered ascending by scheduled execution time."""
        items: list[ScheduledPhase] = []
        page_token = ""
        while True:
            params: dict[str, Any] = {"responseView": "FULL"}
            if page_token:
                params["pageToken"] = page_token
            resp = self._request(
                "GET",
                f"{self.queue_path}/tasks",
                operation="list_tasks",
                params=params,
            )
            try:
                data = resp.json()
            except ValueError as exc:
                logger.error("Cloud Tasks list_tasks returned invalid JSON.")
                raise CloudTasksError("Cloud Tasks list_tasks returned invalid JSON.") from exc

            raw_tasks = data.get("tasks", []) if isinstance(data, dict) else []
            if isinstance(raw_tasks, list):
                for raw_task in raw_tasks:
                    if not isinstance(raw_task, dict):
                        logger.warning("Skipping non-object entry in Cloud Tasks list response.")
                        continue
                    decoded = self._decode_task(raw_task)
                    if decoded is not None:
                        items.append(decoded)

            next_token = data.get("nextPageToken", "") if isinstance(data, dict) else ""
            if not isinstance(next_token, str) or not next_token:
                break
            page_token = next_token

        items.sort(
            key=lambda entry: (
                entry.run_at_epoch_s if entry.run_at_epoch_s is not None else float("inf"),
                entry.task_name,
            )
        )
        return items

    def delete_task(self, task_name: str) -> bool:
        """Delete a single Cloud Task by ID/name; returns False with WARNING if already absent (404)."""
        short_id = self._normalize_task_id(task_name)
        encoded_path = f"{self.queue_path}/tasks/{quote(short_id, safe='')}"
        resp = self._request(
            "DELETE",
            encoded_path,
            operation="delete_task",
            allow_statuses=(404,),
        )
        if resp.status_code == 404:
            logger.warning("Cloud Task already absent during delete: task_name=%s", short_id)
            return False

        logger.info("Deleted Cloud Task: task_name=%s", short_id)
        return True

    def clear_tasks(self, *, exclude_plan_id: str | None = None) -> int:
        """Delete pending Cloud Tasks (optionally keeping tasks matching `exclude_plan_id`)."""
        removed = 0
        for task in self.list_tasks():
            if exclude_plan_id is not None and task.plan_id == exclude_plan_id:
                continue
            if self.delete_task(task.task_name):
                removed += 1
        logger.info(
            "Cleared %d Cloud Task(s) (exclude_plan_id=%s).",
            removed,
            exclude_plan_id or "-",
        )
        return removed


__all__ = [
    "CloudTasksError",
    "CloudTasksScheduler",
    "DEFAULT_CLOUD_TASKS_API_BASE",
]
