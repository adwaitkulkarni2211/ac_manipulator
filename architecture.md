# How This Repo Works (`ac_controller`)

This repository lets you read and control a **Carrier Wi-Fi-CMI** air conditioner from your terminal, Python scripts, or serverless HTTP workers (e.g., GCP Cloud Run + Cloud Tasks) via **Tuya Cloud** and **Google Gemini**.

> If you are opening this repo for the first time, this is the only doc you need. (For the raw reverse-engineering notes behind *why* the hardware behaves like this, see [lessons-learned.md](lessons-learned.md).)

---

## 1. The Big Picture

Under the hood, the Carrier Wi-Fi-CMI AC runs on **Tuya** hardware. Instead of talking in English ("set temp to 24"), the AC exposes 31 numbered settings called **Data Points (DPs)**—like DP `1` (`Power`), DP `2` (`temp_set`), and DP `113` (`digit_light`).

`ac_controller` is **100% stateless and `time.sleep()`-free** so every command or scheduled phase executes in a single fast request:

```text
  You (Terminal / Webhook)
           │
           ▼
   ac_controller/cli.py        ◄── Parses CLI commands (`status`, `on`, `off`, `step`, `set`, `plan`, `run-phase`)
           │
           ├──► ac_controller/planner.py    ◄── Builds privacy-safe prompt & parses Gemini JSON (`delay_s`, `params`)
           │         └──► ac_controller/llm.py       ◄── Single-shot Gemini REST client with instant model failover
           │
           ├──► ac_controller/validator.py  ◄── Simulates `delay_s` timeline, standby DP rules, timers, & wake buffers
           │
           ├──► ac_controller/executor.py   ◄── `PhaseRunner` executes 1 phase & chains Phase N+1 via `PhaseScheduler`
           │
           ▼
   ac_controller/client.py     ◄── Single-shot Tuya Cloud v2.0 client + `DeviceOfflineError` (`40000801`) detection
           │
           ├──► ac_controller/dps.py        ◄── Holds the 31 DP specs & validates types/bounds
           │
           ▼
   Tuya Cloud OpenAPI (v2.0)
```

---

## 2. Stateless Chained Phase Model

Timed sequences (like turning the AC on and blanking the front LED 16 seconds later, or arming `count_off` and then `count_on`) are represented as an ordered list of **atomic DP phases** rather than blocking `time.sleep()` calls:

- **`phase`** (`int`, 1-based): Sequential phase number (`1..N`).
- **`delay_s`** (`int >= 0`): Seconds to wait *before* executing this phase—measured from `now` for Phase 1, and from Phase `N-1` completion for Phase `N > 1`.
- **`params`** (`dict[str, Any]`): Canonical writable Tuya DPs sent in a single `set_properties` call (including `Power` and `step`).
- **`note`** (`str`): Optional diagnostic explanation.

### Chained Scheduling & Retries (`executor.py`)
`PhaseRunner` executes **one phase at a time** and delegates future waits to a `PhaseScheduler` protocol (`schedule(plan_id, phase, delay_s, attempt=1)`):
1. **`start_plan()`**: Validates the plan. If `Phase 1.delay_s == 0`, executes Phase 1 immediately; if `Phase 1.delay_s > 0`, enqueues Phase 1 on `PhaseScheduler` without touching the AC.
2. **`run_phase()`**: Enforces live hardware guards (`PendingPowerOffError` before `count_on > 0`; `PendingTimerError` while `count_on > 0` before a delayed `digit_light=False`), issues `ac.set_properties(cmd.params)`, and enqueues `Phase N+1` (with `delay_s = Phase[N+1].delay_s`) **only after Phase `N` succeeds**.
3. **3-Retry Wake/Offline Handling**: If Tuya reports `is_online=False` (stale cache), `PhaseRunner` still attempts the issue; if Tuya returns `40000801` (`DeviceOfflineError`) or a live guard triggers (`RetryablePhaseError`), `PhaseRunner` defers and re-schedules the **same** phase up to 3 retries (`attempt=1..4`) before logging an `ERROR` and aborting remaining phases.

---

## 3. Hardware Rules Enforced by `validator.py`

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

Fill in `.env` (`TUYA_REGION`, `TUYA_ACCESS_ID`, `TUYA_ACCESS_SECRET`, `TUYA_DEVICE_ID`, `GEMINI_API_KEY`). Runtime settings (`[gemini]` models/timeout, `[planner]` timezone and `system_prompt`) live in [config.toml](config.toml) and can also be loaded from `AC_CONFIG_URI` (local path or `gs://` GCS URI).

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

## 6. What the `recon/` & `plan/` Folders Are

- **`recon/`**: One-off diagnostic and reverse-engineering scripts (`probe_all_dps.py`, `tuya_cloud_probe.py`, etc.). Raw outputs in `recon/captures/` are `.gitignore`d.
- **`plan/`**: Draft design notes for Milestone 2 components (`01-llm-integration.md`, `02-telegram-bot.md`, `03-gcp-deployment.md`).
