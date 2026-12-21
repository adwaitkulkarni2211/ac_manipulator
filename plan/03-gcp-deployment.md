# Step 3: GCP Serverless Deployment (Requirements)

> **Status:** Ready for implementation (aligned with `llm-command-planning` and `chained-phase-execution` specs).

## Goal

Deploy `ac_controller`, the Telegram webhook, and the chained phase runner on Google Cloud Platform (`us-central1`) so it scales to zero between commands and stays within GCP Always Free limits.

---

## Requirements

### 1. HTTP Service & Container Packaging
- Add a lightweight Python web server (FastAPI + Uvicorn) exposing:
  - `POST /webhook/telegram` — Receives Telegram updates, runs `ACPlanner` + `validate_plan`, and enqueues Phase 1 in Cloud Tasks.
  - `POST /tasks/run-phase` — Executes one phase via `PhaseRunner` and chains `Phase N + 1` on success.
  - `GET /healthz` — Health check endpoint.
- Package with a minimal `Dockerfile` and `.dockerignore` (strictly excluding `.env`, `.venv/`, `recon/`, `tests/`, `openspec/`).
- Always run `CarrierAC` in **Cloud transport** mode from GCP (home LAN is unreachable from Cloud Run).

### 2. Scale-to-Zero Compute (`Cloud Run`)
- Deploy to **Cloud Run** in an Always Free region (`us-central1`) with `min-instances=0` so idle compute costs `$0` between requests.
- Keep execution completely stateless and `sleep()`-free inside the container (zero `time.sleep()` calls; `ac_controller` already enforces this).

### 3. Chained Execution (`Cloud Tasks` Only — No Extra DB/State Bucket)
- Use a single **Cloud Tasks** queue (`us-central1`, `max_attempts=4` = 1 initial attempt + 3 retries) to run phases one at a time.
- Implement `CloudTasksScheduler` at `ac_controller/execution/schedulers/cloud_tasks.py` conforming to `PhaseScheduler` (`ac_controller/execution/schedulers/base.py`):
  - Each Cloud Task's JSON payload carries `{plan_id, phase_number, plan}` directly—no Firestore or `active_plan.json` bucket state is required.
  - `PhaseRunner(..., raise_on_retryable=True).run_phase(...)` executes only the requested `phase_number`:
    - On `RetryablePhaseError` (`DeviceOfflineError` `40000801`, `PendingPowerOffError`, `PendingTimerError`), `/tasks/run-phase` returns **HTTP `503`** so Cloud Tasks retries automatically with backoff (up to 3 retries) while Cloud Run scales to zero in between.
    - On success, `PhaseRunner` automatically enqueues `Phase N + 1` with `delay_s=Phase[N + 1].delay_s`.
    - On permanent failure (non-retryable `CarrierACError` or final attempt exhausted), log `ERROR`, send a Telegram alert, and return HTTP `200`/`4xx` (do not enqueue `Phase N + 1`).
- Secure `/tasks/run-phase` with **Cloud Tasks OIDC token verification** (invoker service account) so the endpoint cannot be triggered publicly.

### 4. Config, Secrets & Cost Guardrails
- **Non-secret config & prompt (`config.toml` on GCS):** Upload `config.toml` to a private GCS bucket and set `AC_CONFIG_URI=gs://<bucket>/config.toml` (already supported natively by `ac_controller/config.py` with TTL caching, so model/prompt edits require no redeploy).
- **Secrets (GCP Secret Manager):** Store `TUYA_ACCESS_ID`, `TUYA_ACCESS_SECRET`, `TUYA_DEVICE_ID`, `GEMINI_API_KEY`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_ALLOWED_CHAT_ID`, and `TELEGRAM_WEBHOOK_SECRET` in Secret Manager and inject via Cloud Run `--set-secrets` (or `USE_SECRET_MANAGER=true`).
- Configure Artifact Registry cleanup / minimal image size so container storage remains within free tier limits.
- Set up a GCP Billing Budget Alert (e.g., `$1`) before going live.
- Include deployment scripts/instructions (`gcloud` commands) and an end-to-end smoke-test checklist (health check, webhook registration, Cloud Task dry run).
