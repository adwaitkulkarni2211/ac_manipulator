"""Thin stateless FastAPI HTTP layer for Telegram webhooks and Cloud Tasks phase execution."""

from __future__ import annotations

import hmac
import logging
from typing import Any

from fastapi import FastAPI, Header, Request
from fastapi.responses import JSONResponse

from .bot import PhaseTaskWorker, TelegramBotService
from .client import CarrierAC
from .config import get_secret
from .executor import InMemoryPhaseScheduler, PhaseScheduler
from .planner import ACPlanner
from .telegram import TelegramBotClient

logger = logging.getLogger("ac_controller.server")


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
) -> FastAPI:
    """Create the FastAPI app with injectable services for offline testing."""
    logging.getLogger("httpx").setLevel(logging.WARNING)
    app = FastAPI(title="Carrier AC Telegram Controller", version="1.0.0")
    state: dict[str, Any] = {
        "scheduler": scheduler if scheduler is not None else InMemoryPhaseScheduler(),
        "bot_service": bot_service,
        "phase_worker": phase_worker,
        "webhook_secret": webhook_secret,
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

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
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
        x_cloudtasks_taskretrycount: str = Header(
            default="",
            alias="X-CloudTasks-TaskRetryCount",
        ),
    ) -> JSONResponse:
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

__all__ = ["app", "create_app"]
