# Step 2: Telegram Bot Integration (Requirements)

> **Status:** Ready for implementation (aligned with `llm-command-planning` and `chained-phase-execution` specs).

## Goal

Provide a free, private, instant mobile/desktop chat interface via Telegram to send plain-English AC schedules, inspect status, and cancel or override running plans.

---

## Requirements

### 1. Bot Setup & Webhook Delivery
- Create a Telegram bot via `@BotFather` (`TELEGRAM_BOT_TOKEN`).
- Operate in **webhook mode** (`POST /webhook/telegram`) rather than continuous polling so the Cloud Run service can scale to zero.

### 2. Access Control & Security
- Strictly allowlist only authorized user/chat IDs (`TELEGRAM_ALLOWED_CHAT_ID`) and silently reject or ignore any unauthorized sender.
- Verify Telegram's `X-Telegram-Bot-Api-Secret-Token` header on incoming webhook requests so random callers cannot spoof bot updates.
- Deduplicate Telegram `update_id` deliveries using deterministic Cloud Task names (e.g., `u{update_id}-p1`, where Cloud Tasks rejects duplicates with `ALREADY_EXISTS`) so retries never schedule duplicate tasks or double-toggle the AC.

### 3. Supported Messages & Fast Slash Commands
- **Plain-English messages:**
  1. Fetch optional safe `ACState` via `CarrierAC.get_status()` (logging `WARNING` if `online=False`, still proceeding).
  2. Call `ACPlanner().plan(...)` and `validate_plan(...)`.
  3. If `status != "ok"`, reply with the clarifying question / reason and schedule nothing.
  4. Clear any existing pending tasks in the Cloud Tasks queue, enqueue **Phase 1** via `CloudTasksScheduler` (with `delay_s=phase_1.delay_s` and deterministic `u{update_id}-p1` task ID), and reply immediately with the plan summary, phase delays (`delay_s`), and expected beep/LED behavior.
- **Instant slash commands** (bypass the LLM for speed and zero token cost):
  - `/status` — Show current power, online flag, target/room temp, LED state, active hardware timers (`count_on` / `count_off`), and any next pending Cloud Task from `list_tasks()`.
  - `/cancel` — Delete pending tasks from the Cloud Tasks queue (`list_tasks()` + `delete_task()`) and clear any armed AC timers (`count_on=0`, `count_off=0`).
  - `/off` — Delete pending tasks, send single-shot `Power=False`, and enqueue a `delay_s=2` Cloud Task for `digit_light=False` (no in-process `sleep()`).
  - `/led_off` — Send `set_properties({"digit_light": False})`.
  - `/help` — Show usage examples.

### 4. Responsiveness & Overnight UX
- Acknowledge Telegram webhook requests quickly (`< 5s`, no `time.sleep()` or blocking multi-phase waits inside the webhook handler).
- Keep overnight background phase executions **quiet** in Telegram on success (avoid waking the user at 3:00 AM with notifications).
- Send proactive Telegram alerts **only** when a scheduled phase fails permanently after all Cloud Tasks retries (`3` retries / `4` total attempts) or requires manual intervention.
- Never leak API keys, Tuya secrets, or raw stack traces into chat replies.
