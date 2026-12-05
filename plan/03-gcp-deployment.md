# Step 3: GCP Serverless Deployment (Draft Requirements)

> **Status:** Draft requirements only — nothing is concrete yet.

## Goal

Deploy the Python `ac_controller` service, LLM planner, and Telegram webhook on Google Cloud Platform (`us-central1`) so it scales to zero between commands and stays within GCP Always Free limits.

---

## Requirements

### 1. HTTP Service & Container Packaging
- Add a lightweight Python web server (e.g., FastAPI + Uvicorn) exposing:
  - `POST /webhook/telegram` — Receives Telegram messages.
  - `POST /tasks/run-phase` — Executes scheduled future AC phases.
  - `GET /healthz` — Health check endpoint.
- Package with a minimal `Dockerfile` and `.dockerignore` (strictly excluding `.env`, `.venv/`, `recon/captures/`, and test/dev artifacts).
- Always run `CarrierAC` in **Cloud transport** mode from GCP (home LAN is unreachable from Cloud Run).

### 2. Scale-to-Zero Compute (`Cloud Run`)
- Deploy to **Cloud Run** in an Always Free region (`us-central1`) with `min-instances=0` so idle compute costs `$0` between requests.
- Keep execution stateless inside the container (`no time.sleep(1800)` loops inside HTTP handlers).

### 3. Delayed Execution (`Cloud Tasks`) & State Coordination
- Use **Cloud Tasks** (`us-central1`) to schedule future phase callbacks at exact timestamps (`T+31m`, `03:00:20`, optional `04:01`) and let Cloud Run sleep in between.
- Secure `/tasks/run-phase` with **Cloud Tasks OIDC token verification** (invoker service account) so the endpoint cannot be triggered publicly.
- Persist lightweight active schedule state (`schedule_id`, planned phases, status) in a minimal cloud store (e.g., Firestore Native mode free tier or Cloud Storage JSON):
  - Every queued task checks that its `schedule_id` matches the active state before touching the AC (canceled or superseded plans become instant no-ops).
  - Phase 2 (`arm_wake`) checks `get_status().power is False` before sending `count_on` so an unfinished `count_off` timer is never accidentally wiped; if `power` is still `True`, reschedule slightly later with bounded retries.

### 4. Secrets, Reliability & Cost Guardrails
- Inject configuration (`TUYA_REGION`, `TUYA_ACCESS_ID`, `TUYA_ACCESS_SECRET`, `TUYA_DEVICE_ID`, `GEMINI_API_KEY`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_ALLOWED_CHAT_ID`, `TELEGRAM_WEBHOOK_SECRET`, timezone, task queue config) via Cloud Run env vars / Secret Manager.
- Configure Artifact Registry cleanup / minimal image size so container storage remains within free tier limits.
- Set up a GCP Billing Budget Alert (e.g., `$1`) before going live.
- Include deployment scripts/instructions (`gcloud` commands) and an end-to-end smoke-test checklist (health check, webhook registration, Cloud Task dry run).
