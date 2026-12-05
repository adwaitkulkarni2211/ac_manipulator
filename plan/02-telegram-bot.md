# Step 2: Telegram Bot Integration (Draft Requirements)

> **Status:** Draft requirements only — nothing is concrete yet.

## Goal

Provide a free, private, instant mobile/desktop chat interface via Telegram to send plain-English AC schedules, inspect status, and cancel or override running plans.

---

## Requirements

### 1. Bot Setup & Webhook Delivery
- Create a Telegram bot via `@BotFather` (`TELEGRAM_BOT_TOKEN`).
- Operate in **webhook mode** (`/webhook/telegram` HTTPS POST endpoint) rather than continuous polling so the host server can scale to zero.

### 2. Access Control & Security
- Strictly allowlist only authorized user/chat IDs (`TELEGRAM_ALLOWED_CHAT_ID`) and silently reject or ignore any unauthorized sender.
- Verify Telegram's `X-Telegram-Bot-Api-Secret-Token` header on incoming webhook requests so random callers cannot spoof bot updates.
- Deduplicate Telegram `update_id` deliveries so retries never schedule duplicate tasks or double-toggle the AC.

### 3. Supported Messages & Fast Slash Commands
- **Plain-English messages:** Forward text to Step 1 (LLM planner), schedule/execute Phase 1, and reply with exact local timestamps (`Asia/Kolkata`) plus expected beep/LED behavior.
- **Instant slash commands** (bypass the LLM for speed and zero token cost):
  - `/status` — Show current power, target/room temp, LED state, and any active countdown/scheduled plan.
  - `/cancel` — Invalidate the active scheduled plan and clear any armed AC timers (`count_on=0`, `count_off=0`).
  - `/off` — Turn the AC off cleanly (`keep_leds_off=True`) and invalidate pending wakeups.
  - `/led_off` — Send `digit_light=False`.
  - `/help` — Show usage examples.

### 4. Responsiveness & Overnight UX
- Acknowledge Telegram webhook requests quickly (avoid blocking for long delays like 16s `"CL"` waits inside the webhook request itself).
- Keep overnight background phase executions **quiet** in Telegram on success (avoid waking the user at 3:00 AM with notifications).
- Send proactive Telegram alerts **only** when a scheduled phase fails after retries or requires manual intervention.
- Never leak API keys, Tuya secrets, or raw stack traces into chat replies.
