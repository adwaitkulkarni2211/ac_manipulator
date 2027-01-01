"""Thin stateless FastAPI HTTP layer for Telegram webhooks and Cloud Tasks phase execution."""

from __future__ import annotations

import hmac
import logging
import os
from collections.abc import Callable, Mapping
from typing import Any

from fastapi import FastAPI, Header, Request
from fastapi.responses import JSONResponse

from .ac import CarrierAC
from .config import get_secret
from .execution import (
    CloudTasksScheduler,
    InMemoryPhaseScheduler,
    PhaseScheduler,
    PhaseTaskWorker,
)
from .logging_config import configure_logging
from .planning import ACPlanner
from .telegram import TelegramBotClient, TelegramBotService

logger = logging.getLogger(__name__)

TaskAuthVerifier = Callable[[str | None], Mapping[str, Any]]
_ALLOWED_GOOGLE_ISSUERS = frozenset({"accounts.google.com", "https://accounts.google.com"})


class OIDCAuthError(Exception):
    """Raised when OIDC Bearer token verification fails on /tasks/run-phase."""

    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.message = message


def _default_google_id_token_verifier(token: str, audience: str) -> Mapping[str, Any]:
    from google.auth.transport.requests import Request as GoogleAuthRequest
    from google.oauth2 import id_token

    return id_token.verify_oauth2_token(token, GoogleAuthRequest(), audience=audience)


class OIDCTaskVerifier:
    """Verifies Google-signed OIDC Bearer tokens sent by Cloud Tasks to /tasks/run-phase."""

    def __init__(
        self,
        *,
        audience: str,
        service_account_email: str,
        token_verifier: Callable[[str, str], Mapping[str, Any]] | None = None,
    ) -> None:
        self.audience = audience.strip()
        self.service_account_email = service_account_email.strip().lower()
        self._token_verifier = token_verifier or _default_google_id_token_verifier
        if not self.audience or not self.service_account_email:
            raise ValueError("OIDCTaskVerifier requires non-empty audience and service_account_email.")

    def __call__(self, authorization_header: str | None) -> Mapping[str, Any]:
        raw = (authorization_header or "").strip()
        parts = raw.split(None, 1)
        if len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1].strip():
            logger.warning("Rejected /tasks/run-phase: missing or malformed Authorization Bearer header.")
            raise OIDCAuthError(401, "Missing or invalid Authorization Bearer token.")

        token = parts[1].strip()
        try:
            claims = self._token_verifier(token, self.audience)
        except Exception as exc:
            logger.warning(
                "Rejected /tasks/run-phase: OIDC token verification failed (%s).",
                type(exc).__name__,
            )
            raise OIDCAuthError(401, "Invalid OIDC Bearer token.") from None

        if not isinstance(claims, Mapping):
            logger.warning("Rejected /tasks/run-phase: OIDC verifier returned non-mapping claims.")
            raise OIDCAuthError(401, "Invalid OIDC Bearer token claims.")

        issuer = str(claims.get("iss") or "").strip()
        if issuer and issuer not in _ALLOWED_GOOGLE_ISSUERS:
            logger.warning("Rejected /tasks/run-phase: unexpected OIDC issuer %r.", issuer)
            raise OIDCAuthError(401, "Invalid OIDC token issuer.")

        if claims.get("email_verified") is not True:
            logger.warning("Rejected /tasks/run-phase: OIDC email_verified claim is not true.")
            raise OIDCAuthError(403, "OIDC token email is not verified.")

        email = str(claims.get("email") or "").strip().lower()
        if not email or not hmac.compare_digest(email, self.service_account_email):
            logger.warning(
                "Rejected /tasks/run-phase: unauthorized OIDC service account %r.",
                email or "-",
            )
            raise OIDCAuthError(403, "Unauthorized OIDC service account.")

        logger.info("Verified OIDC invocation on /tasks/run-phase for service account %s.", email)
        return claims


def build_default_scheduler() -> PhaseScheduler:
    """Select CloudTasksScheduler in cloud environments, else InMemoryPhaseScheduler locally."""
    cloud_queue = os.getenv("CLOUD_TASKS_QUEUE", "").strip()
    k_service = os.getenv("K_SERVICE", "").strip()
    if cloud_queue or k_service:
        scheduler = CloudTasksScheduler.from_env()
        logger.info(
            "Selected CloudTasksScheduler backend: queue=%s",
            scheduler.queue_path,
        )
        return scheduler

    logger.info("Selected InMemoryPhaseScheduler backend for local runtime.")
    return InMemoryPhaseScheduler()


def _build_default_runtime(
    scheduler: PhaseScheduler,
) -> tuple[TelegramBotService, PhaseTaskWorker]:
    ac = CarrierAC()
    planner = ACPlanner()
    messenger = TelegramBotClient()
    allowed_raw = get_secret("TELEGRAM_ALLOWED_CHAT_ID")
    webhook_secret = get_secret("TELEGRAM_WEBHOOK_SECRET")
    secrets = (messenger.bot_token, webhook_secret)
    bot_service = TelegramBotService(
        ac=ac,
        planner=planner,
        scheduler=scheduler,
        messenger=messenger,
        allowed_chat_ids=allowed_raw,
        secrets=secrets,
    )
    phase_worker = PhaseTaskWorker(
        ac=ac,
        scheduler=scheduler,
        messenger=messenger,
        alert_chat_id=bot_service.primary_chat_id,
        secrets=secrets,
    )
    return bot_service, phase_worker


def create_app(
    *,
    bot_service: TelegramBotService | None = None,
    phase_worker: PhaseTaskWorker | None = None,
    webhook_secret: str | None = None,
    scheduler: PhaseScheduler | None = None,
    task_auth_verifier: TaskAuthVerifier | None = None,
) -> FastAPI:
    """Create the FastAPI app with injectable services for offline testing."""
    configure_logging()
    logging.getLogger("httpx").setLevel(logging.WARNING)
    app = FastAPI(title="Carrier AC Telegram Controller", version="1.0.0")
    state: dict[str, Any] = {
        "scheduler": scheduler if scheduler is not None else build_default_scheduler(),
        "bot_service": bot_service,
        "phase_worker": phase_worker,
        "webhook_secret": webhook_secret,
        "task_auth_verifier": task_auth_verifier,
    }

    def get_bot_service() -> TelegramBotService:
        if state["bot_service"] is None:
            svc, worker = _build_default_runtime(state["scheduler"])
            state["bot_service"] = svc
            if state["phase_worker"] is None:
                state["phase_worker"] = worker
        return state["bot_service"]

    def get_phase_worker() -> PhaseTaskWorker:
        if state["phase_worker"] is None:
            svc, worker = _build_default_runtime(state["scheduler"])
            if state["bot_service"] is None:
                state["bot_service"] = svc
            state["phase_worker"] = worker
        return state["phase_worker"]

    def get_expected_secret() -> str:
        if state["webhook_secret"] is not None:
            return str(state["webhook_secret"]).strip()
        return get_secret("TELEGRAM_WEBHOOK_SECRET").strip()

    def verify_task_request(authorization: str | None) -> JSONResponse | None:
        injected = state["task_auth_verifier"]
        if injected is not None:
            try:
                injected(authorization)
            except OIDCAuthError as exc:
                return JSONResponse(status_code=exc.status_code, content={"detail": exc.message})
            return None

        k_service = os.getenv("K_SERVICE", "").strip()
        expected_sa = os.getenv("CLOUD_TASKS_OIDC_SERVICE_ACCOUNT", "").strip()
        explicit_aud = os.getenv("CLOUD_TASKS_OIDC_AUDIENCE", "").strip()
        expected_aud = (explicit_aud or os.getenv("CLOUD_TASKS_TARGET_URL", "")).strip()

        if not (k_service or expected_sa or explicit_aud):
            return None

        if not expected_sa or not expected_aud:
            logger.error(
                "Fail-closed on /tasks/run-phase: OIDC auth required (K_SERVICE=%s) "
                "but CLOUD_TASKS_OIDC_SERVICE_ACCOUNT or CLOUD_TASKS_OIDC_AUDIENCE is missing.",
                k_service or "-",
            )
            return JSONResponse(
                status_code=500,
                content={"detail": "OIDC task authentication is misconfigured."},
            )

        verifier = OIDCTaskVerifier(
            audience=expected_aud,
            service_account_email=expected_sa,
        )
        try:
            verifier(authorization)
        except OIDCAuthError as exc:
            return JSONResponse(status_code=exc.status_code, content={"detail": exc.message})
        return None

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/webhook/telegram")
    async def telegram_webhook(
        request: Request,
        x_telegram_bot_api_secret_token: str = Header(
            default="",
            alias="X-Telegram-Bot-Api-Secret-Token",
        ),
    ) -> JSONResponse:
        expected = get_expected_secret()
        if not expected or not hmac.compare_digest(
            x_telegram_bot_api_secret_token,
            expected,
        ):
            logger.warning("Rejected Telegram webhook with missing or invalid secret token header.")
            return JSONResponse(
                status_code=403,
                content={"detail": "Invalid webhook secret token."},
            )

        try:
            payload = await request.json()
        except ValueError:
            logger.warning("Rejected Telegram webhook with invalid JSON body.")
            return JSONResponse(status_code=400, content={"detail": "Invalid JSON payload."})

        if not isinstance(payload, dict):
            logger.warning("Rejected Telegram webhook with non-object JSON payload.")
            return JSONResponse(status_code=400, content={"detail": "JSON payload must be an object."})

        get_bot_service().handle_update(payload)
        return JSONResponse(status_code=200, content={"ok": True})

    @app.post("/tasks/run-phase")
    async def run_phase_task(
        request: Request,
        authorization: str | None = Header(default=None, alias="Authorization"),
        x_cloudtasks_taskretrycount: str = Header(
            default="",
            alias="X-CloudTasks-TaskRetryCount",
        ),
    ) -> JSONResponse:
        auth_error = verify_task_request(authorization)
        if auth_error is not None:
            return auth_error

        try:
            payload = await request.json()
        except ValueError:
            logger.warning("Rejected /tasks/run-phase with invalid JSON body.")
            return JSONResponse(status_code=400, content={"detail": "Invalid JSON payload."})

        if not isinstance(payload, dict):
            return JSONResponse(status_code=400, content={"detail": "JSON payload must be an object."})

        for key in ("plan_id", "phase_number", "plan"):
            if key not in payload:
                return JSONResponse(
                    status_code=400,
                    content={"detail": f"Missing required field {key!r}."},
                )

        task_payload = dict(payload)
        if task_payload.get("attempt") is None:
            retry_count_raw = x_cloudtasks_taskretrycount.strip()
            try:
                retry_count = max(0, int(retry_count_raw)) if retry_count_raw else 0
            except ValueError:
                logger.warning(
                    "Invalid X-CloudTasks-TaskRetryCount header value %r; defaulting to 0.",
                    retry_count_raw,
                )
                retry_count = 0
            task_payload["attempt"] = retry_count + 1

        logger.info(
            "Received /tasks/run-phase: plan_id=%s phase_number=%s attempt=%s",
            task_payload["plan_id"],
            task_payload["phase_number"],
            task_payload["attempt"],
        )
        result = get_phase_worker().execute(task_payload, external_retries=True)
        if result["status"] == "retryable":
            return JSONResponse(status_code=503, content=result)
        return JSONResponse(status_code=200, content=result)

    return app


app = create_app()

__all__ = [
    "OIDCAuthError",
    "OIDCTaskVerifier",
    "TaskAuthVerifier",
    "app",
    "build_default_scheduler",
    "create_app",
]
