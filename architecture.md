# How This Repo Works (`ac_controller`)

This repository lets you read and control a **Carrier Wi-Fi-CMI** air conditioner from your terminal, Python scripts, or serverless HTTP workers (e.g., GCP Cloud Run + Cloud Tasks) via **Tuya Cloud** and **Google Gemini**.

> If you are opening this repo for the first time, this is the only doc you need. (For the raw reverse-engineering notes behind *why* the hardware behaves like this, see [lessons-learned.md](lessons-learned.md).)

---

## 1. The Big Picture

Under the hood, the Carrier Wi-Fi-CMI AC runs on **Tuya** hardware. Instead of talking in English ("set temp to 24"), the AC exposes 31 numbered settings called **Data Points (DPs)**—like DP `1` (`Power`), DP `2` (`temp_set`), and DP `113` (`digit_light`).

`ac_controller` is **100% stateless and `time.sleep()`-free** so every command or scheduled phase executes in a single fast request:

```text
  You (Terminal / Telegram Phone / Webhook)
           │
           ├──► ac_controller/server.py            ◄── FastAPI (`GET /health`, `POST /webhook/telegram`, `POST /tasks/run-phase` with OIDC)
           ├──► ac_controller/cli.py               ◄── CLI (`status`, `on`, `off`, `step`, `set`, `plan`, `run-phase`, `local-bot`, `set-webhook`)
           │         │
           │         ▼
           │    ac_controller/telegram/            ◄── `client.py`, `sanitizer.py`, `formatting.py`, `service.py`
           │         │
           │         ▼
           │    ac_controller/execution/           ◄── `runner.py`, `worker.py`, `schedulers/{base.py,local.py,cloud_tasks.py}`
           │         │
           │         ├──► ac_controller/planning/  ◄── `llm.py` (Gemini REST), `planner.py`, `validator.py`
           │         └──► ac_controller/ac/        ◄── `dps.py` (31 DPs), `models.py` (`ACState`), `client.py` (Tuya Cloud v2.0)
           │
           ├──► ac_controller/config.py            ◄── TOML/GCS config & `.env`/Secret Manager loader
           └──► ac_controller/gcp_auth.py          ◄── Shared GCP OAuth token helper (ADC + Metadata Server)
           │
           ▼
   Tuya Cloud OpenAPI (v2.0)
```

### Package Layout

```text
ac_controller/
├── __init__.py                 # Stable top-level public API re-exports (no FastAPI import)
├── config.py                   # TOML/GCS config & .env/Secret Manager secrets
├── gcp_auth.py                 # Shared GCP OAuth token acquisition (google-auth ADC + Metadata Server)
├── cli.py                      # Entrypoint: python -m ac_controller.cli (+ local-bot, set-webhook)
├── server.py                   # Entrypoint: uvicorn ac_controller.server:app (OIDC-protected /tasks/run-phase)
├── ac/
│   ├── dps.py                  # 31 Carrier CMI DP specs & coercion rules
│   ├── models.py               # Pure ACState dataclass (decoupled from tinytuya)
│   └── client.py               # CarrierAC, CarrierACError, RetryablePhaseError, DeviceOfflineError
├── planning/
│   ├── llm.py                  # LLMProvider protocol, LLMError, GeminiProvider
│   ├── planner.py              # ACCommandPlan, PlannedCommand, ACPlanner, prompt builder
│   └── validator.py            # PlanValidationError, ValidatedPlan, validate_plan
├── execution/
│   ├── runner.py               # PhaseRunner, results, live hardware guard errors
│   ├── worker.py               # PhaseTaskWorker (quiet success, retry signaling, failure alerts)
│   └── schedulers/
│       ├── base.py             # PhaseScheduler protocol, ScheduledPhase, DuplicateTaskError
│       ├── local.py            # RecordingScheduler, InMemoryPhaseScheduler
│       └── cloud_tasks.py      # CloudTasksScheduler (Cloud Tasks v2 REST via httpx + OIDC)
└── telegram/
    ├── client.py               # TelegramMessenger protocol, TelegramError, TelegramBotClient
    ├── sanitizer.py            # Secret, bot-URL, device-ID, and traceback scrubbers
    ├── formatting.py           # HELP_TEXT, allowlist parser, status & beep/LED formatters
    └── service.py              # TelegramBotService (allowlist, dedup, slash & NL routing)
```

Tests mirror the exact same layout under `tests/` (`tests/ac/`, `tests/planning/`, `tests/execution/`, `tests/telegram/`, plus `tests/test_config.py`, `tests/test_cli.py`, and `tests/test_server.py`).

---

## 2. Stateless Chained Phase Model

Timed sequences (like turning the AC on and blanking the front LED 16 seconds later, or arming `count_off` and then `count_on`) are represented as an ordered list of **atomic DP phases** rather than blocking `time.sleep()` calls:

- **`phase`** (`int`, 1-based): Sequential phase number (`1..N`).
- **`delay_s`** (`int >= 0`): Seconds to wait *before* executing this phase—measured from `now` for Phase 1, and from Phase `N-1` completion for Phase `N > 1`.
- **`params`** (`dict[str, Any]`): Canonical writable Tuya DPs sent in a single `set_properties` call (including `Power` and `step`).
- **`note`** (`str`): Optional diagnostic explanation.

### Chained Scheduling & Retries (`execution/`)
`PhaseRunner` (`execution/runner.py`) executes **one phase at a time** and delegates future waits to a `PhaseScheduler` protocol (`execution/schedulers/base.py`: `schedule(plan_id, phase, delay_s, attempt=1, *, plan=None, task_name=None)`, `list_tasks()`, `delete_task(task_name)`, `clear_tasks(exclude_plan_id=...)`):
1. **`start_plan()`**: Validates the plan. If `Phase 1.delay_s == 0`, executes Phase 1 immediately; if `Phase 1.delay_s > 0`, enqueues Phase 1 on `PhaseScheduler` with the full `ACCommandPlan` payload and deterministic `task_name` (`{plan_id}-p{phase}`) without touching the AC.
2. **`run_phase()`**: Enforces live hardware guards (`PendingPowerOffError` before `count_on > 0`; `PendingTimerError` while `count_on > 0` before a delayed `digit_light=False`), issues `ac.set_properties(cmd.params)`, and enqueues `Phase N+1` (with `delay_s = Phase[N+1].delay_s`, full `plan`, and `task_name="{plan_id}-p{next_phase}"`) **only after Phase `N` succeeds**.
3. **3-Retry Wake/Offline Handling**: If Tuya reports `is_online=False` (stale cache), `PhaseRunner` still attempts the issue; if Tuya returns `40000801` (`DeviceOfflineError`) or a live guard triggers (`RetryablePhaseError`), `PhaseRunner` defers and re-schedules the **same** phase up to 3 retries (`attempt=1..4`) before logging an `ERROR` and aborting remaining phases.
4. **Deduplication & Tombstones**: `InMemoryPhaseScheduler` (used by `local-bot` and default local FastAPI state) is thread-safe, orders pending tasks by `run_at_epoch_s`, supports `pop_due_tasks()`, and retains a bounded tombstone set (`max_tombstones=2048`) so duplicate deterministic task names raise `DuplicateTaskError` even after a task completes or is deleted.

---

## 2.5. Telegram Bot & HTTP Interface

The Telegram integration shares one transport-agnostic domain layer (`ac_controller/telegram/service.py` + `ac_controller/execution/worker.py`) across both FastAPI (`ac_controller/server.py`) and local polling (`ac_controller/cli.py local-bot`), using a direct `httpx` client (`telegram/client.py`), reply formatters (`telegram/formatting.py`), and centralized secret/traceback sanitizer (`telegram/sanitizer.py`).

### HTTP Endpoints (`ac_controller/server.py`)
- **`GET /health`**: Liveness check returning `{"status": "ok"}` (avoids `/*z` paths, which Cloud Run's Google Front End reserves at the edge).
- **`POST /webhook/telegram`**: Validates `X-Telegram-Bot-Api-Secret-Token` in constant time (`hmac.compare_digest`; returns HTTP `403` on mismatch), silently ignores non-allowlisted `chat.id` senders (HTTP `200`, `WARNING` log, zero reply), deduplicates incoming updates via deterministic task IDs (`u{update_id}-p1` / `u{update_id}-off-led`) **before** cancelling older pending plans, and replies `< 5s`.
- **`POST /tasks/run-phase`**: Executes one scheduled phase payload (`{plan_id, phase_number, plan, attempt?}`, falling back to `X-CloudTasks-TaskRetryCount + 1` when `attempt` is omitted). Returns HTTP `503` on retryable deferrals while retries remain, HTTP `200` quietly on success, and HTTP `200` (`"status": "failed_permanently"`) after sending one sanitized Telegram alert on non-retryable or retry-exhausted failure.

### Telegram Slash Commands
- **`/status`**: Live AC state, `online` flag, hardware timers (`count_on`/`count_off`), and next pending scheduled task.
- **`/cancel`**: Deletes all queued tasks and clears `count_on=0` or `count_off=0` **only** when currently `> 0`.
- **`/off`**: Deduplicates `u{update_id}-off-led`, clears older plans, sends immediate `Power=False`, and queues `delay_s=2` `digit_light=False` (zero `time.sleep()`).
- **`/led_off`**: Sends `digit_light=False`.
- **`/help` / `/start`**: Shows supported commands and plain-English examples.
- **Plain-English text**: Reads live status (proceeding with a `WARNING` if `online=False`), runs `ACPlanner.plan()` + `validate_plan()`, replies with clarifying question/reason if `status != "ok"`, or enqueues Phase 1 (`u{update_id}-p1`), clears older plans, and replies with phase delays and beep/LED notes.

---

## 3. Hardware Rules Enforced by `planning/validator.py`

1. **Standby DP restriction (`Power=False`)**: The indoor MCU silently ignores operating settings (`temp_set`, `mode`, `windspeed`, `mute`, `turbo`, `eco`, `sleep`, `flexicool`, `vertical_shake`, `horizontal_shake`, `step`) while `Power` is `False` (or alongside `count_on`). `validate_plan()` rejects them unless `Power=True` is in the same phase or they run in a post-wake phase after `count_on` completes.
2. **Power-on `"CL"` window (16s) & post-`count_on` buffer (80s)**: Every power-on resets `digit_light=True` and shows `"CL"` for ~16s. `validate_plan()` requires `delay_s >= 16` after `Power=True`, and `>= count_on * 60 + 80` seconds after arming `count_on` (accounting for 1-minute MCU tick jitter + `"CL"`), before blanking `digit_light=False`.
3. **Timer bounds & exclusivity**: `count_off` accepts `0` or `30..1440` minutes (`<30m` must schedule `Power=False` via `delay_s`). `count_on` and `count_off` share one MCU timer slot and cannot overlap.
4. **Silent timer arming**: `digit_light` must be `False` before arming `count_on` or `count_off` so the unit does not beep unnecessarily.

---

## 4. Hardware Beep Rules (Good to Know Before Automating)

This Carrier model has **no buzzer-mute DP** (`mute=True` only switches the fan to ultra-quiet mode). Instead, whether the AC beeps depends on `digit_light`:

- **Always beeps (cannot be silenced over Wi-Fi):**
  - Turning power **ON** or **OFF** (`Power=true/false`) triggers a power beep and resets `digit_light=True`.
  - Sending `digit_light=False` to turn the display/Wi-Fi LED off beeps once.
- **Completely silent (`0` beeps):**
  - Once `DigitLED` is already `False` (`status` shows `DigitLED=False`), **do not** include `digit_light=false` again. Changing temperature (`set temp_set=26`), fan speed (`set windspeed=2`), pulsing the louver (`step`), or setting hardware timers (`count_on` / `count_off`) makes **zero sound**.

---

## 5. Setup & Daily Usage

### Prerequisites & Installation
- Python 3.10+
- AC paired in the **Smart Life** mobile app and linked to a **Tuya IoT Platform** Cloud Project (`https://iot.tuya.com` -> Cloud -> Development).

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
Copy-Item .env.example .env
```

Fill in `.env` (`TUYA_REGION`, `TUYA_ACCESS_ID`, `TUYA_ACCESS_SECRET`, `TUYA_DEVICE_ID`, `GEMINI_API_KEY`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_ALLOWED_CHAT_ID`, `TELEGRAM_WEBHOOK_SECRET`). Runtime settings (`[gemini]` models/timeout, `[planner]` timezone and `system_prompt`) live in [config.toml](config.toml) and can also be loaded from `AC_CONFIG_URI` (local path or `gs://` GCS URI).

### Run the Offline Tests
```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

### CLI Cheat Sheet

Common flag accepted after any subcommand: `--json` (prints raw JSON instead of summary text).

> **Note on `on`, `off`, and `step`:** Because `ac_controller` is `sleep()`-free, `on`, `off`, and `step` are single-shot commands. `on` does not block 16s to blank `digit_light`, and `off` does not block 2s to blank the standby LED—run `set digit_light=false` afterward or use `plan`.

```powershell
# Read current AC state (or see all 31 DPs)
.\.venv\Scripts\python.exe -m ac_controller.cli status
.\.venv\Scripts\python.exe -m ac_controller.cli list-dps

# Single-shot direct controls
.\.venv\Scripts\python.exe -m ac_controller.cli on --temp 25 --mode cold --fan 3
.\.venv\Scripts\python.exe -m ac_controller.cli off
.\.venv\Scripts\python.exe -m ac_controller.cli step
.\.venv\Scripts\python.exe -m ac_controller.cli set temp_set=26 windspeed=2
.\.venv\Scripts\python.exe -m ac_controller.cli set digit_light=false

# Plan with Gemini (dry-run, or --execute Phase 1 and show scheduled Phase 2)
.\.venv\Scripts\python.exe -m ac_controller.cli plan "turn on at 25C and blank display" --with-state
.\.venv\Scripts\python.exe -m ac_controller.cli plan "turn off in 30 mins" --with-state --execute --json

# Manually trigger a specific phase from a saved plan JSON file
.\.venv\Scripts\python.exe -m ac_controller.cli run-phase plan.json --phase 2 --plan-id local-1

# Run the Telegram bot locally without ngrok or Cloud Run (polling + InMemoryPhaseScheduler)
.\.venv\Scripts\python.exe -m ac_controller.cli local-bot --poll-timeout 2
# Add --delete-webhook only if you want to detach an active production webhook first

# Run the FastAPI HTTP server locally
.\.venv\Scripts\python.exe -m uvicorn ac_controller.server:app --host 0.0.0.0 --port 8080
```

### Using `ac_controller` in Python

```python
from ac_controller import ACPlanner, CarrierAC, PhaseRunner, RecordingScheduler, validate_plan

ac = CarrierAC()
state = ac.get_status()
plan = ACPlanner().plan("turn on at 25C", state=state)
validated = validate_plan(plan, initial_state=state)

scheduler = RecordingScheduler()
runner = PhaseRunner(ac, scheduler)
start_res = runner.start_plan(validated)
print(start_res.status, scheduler.scheduled)
```

---

## 5.5. GCP Serverless Deployment & Runbook (Step 3)

`ac_controller` runs 24/7 on **Google Cloud Run v2** (`min_instance_count = 0`, `max_instance_count = 2`, `cpu_idle = true`) paired with **Cloud Tasks** (`ac-phase-queue`, `max_attempts = 4`) in `asia-south1`, managed declaratively under `infra/` and deployed via keyless GitHub Actions Workload Identity Federation (WIF).

```text
Telegram Phone
     │  POST /webhook/telegram (+ X-Telegram-Bot-Api-Secret-Token)
     ▼
Cloud Run (ac-controller, min=0)
     ├──► CloudTasksScheduler (httpx -> Cloud Tasks v2 REST)
     │         └──► ac-phase-queue (max_attempts=4, OIDC token as ac-controller-runtime)
     │                   └──► POST /tasks/run-phase (Authorization: Bearer <Google OIDC JWT>)
     │                             └──► OIDCTaskVerifier -> PhaseTaskWorker -> Tuya Cloud
     ├──► GCS config bucket (gs://<project>-config/config.toml, TTL cached)
     └──► Secret Manager (6 secrets mounted as env vars; never in Terraform state)
```

### Infrastructure & Workflows
- **`Dockerfile` / `.dockerignore`**: Slim `python:3.12-slim` non-root container (`USER app`) listening on `${PORT:-8080}`, excluding `.env*`, `.venv/`, `recon/`, `tests/`, `openspec/`, `plan/`, `infra/`, `.github/`, and `notes.txt`.
- **`infra/` (`versions.tf`, `variables.tf`, `main.tf`, `outputs.tf`)**: Flat Terraform root with remote `backend "gcs" {}`. Provisions required GCP APIs, Artifact Registry repo (keeps 2 most recent images), private GCS config bucket (bucket + IAM **only**—never manages `config.toml`), Cloud Tasks queue (`max_attempts = 4`), least-privilege `ac-controller-runtime` SA with IAM bindings to the 6 existing Secret Manager secrets (`data.google_secret_manager_secret`), deterministic Cloud Run target/OIDC URL wiring, and scale-to-zero Cloud Run v2 with `TELEGRAM_ALLOWED_CHAT_ID`.
- **`.github/workflows/ci.yml`** (PRs): Runs offline `unittest` suite, Docker build check, `terraform fmt -check` / `terraform validate`, and keyless `terraform plan` on same-repo PRs.
- **`.github/workflows/deploy.yml`** (push to `main` / manual dispatch): Runs tests, authenticates via WIF (no static JSON keys), ensures Artifact Registry exists, builds & pushes the SHA-tagged image, runs `terraform apply` (without touching `config.toml`), checks `GET /health`, and registers the Telegram webhook via `python -m ac_controller.cli set-webhook`.
- **`.github/workflows/sync-config.yml`** (**manual `workflow_dispatch` only**): Explicitly uploads `config.toml` to `gs://${GCP_PROJECT_ID}-config/config.toml` so normal code merges never overwrite live prompt/model edits in GCS.

### Operator Runbook
1. **Initial go-live**: Merge to `main` (runs `deploy.yml`), then click **Run workflow** once on `sync-config.yml` to seed `gs://<project>-config/config.toml`.
2. **Updating `config.toml` from git**: Edit `config.toml`, merge, then explicitly trigger `sync-config.yml`.
3. **Switching back to local laptop testing**: Run `.\.venv\Scripts\python.exe -m ac_controller.cli local-bot --delete-webhook`.
4. **Re-attaching Cloud Run webhook**: Run `.\.venv\Scripts\python.exe -m ac_controller.cli set-webhook --url "https://<service-url>/webhook/telegram"` (or re-run `deploy.yml`).

---

## 6. What the `recon/` & `plan/` Folders Are

- **`recon/`**: One-off diagnostic and reverse-engineering scripts (`probe_all_dps.py`, `tuya_cloud_probe.py`, etc.). Raw outputs in `recon/captures/` are `.gitignore`d.
- **`plan/`**: Draft design notes for Milestone 2 components (`01-llm-integration.md`, `02-telegram-bot.md`, `03-gcp-deployment.md`).
