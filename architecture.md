# How This Repo Works (`ac_controller`)

This repository lets you read and control a **Carrier Wi-Fi-CMI** air conditioner from your terminal or Python scripts over the internet via **Tuya Cloud** (so it works from anywhere, including cloud runners/schedulers).

> If you are opening this repo for the first time, this is the only doc you need. (For the raw reverse-engineering notes behind *why* the hardware behaves like this, see [lessons-learned.md](lessons-learned.md).)

---

## 1. The Big Picture

Under the hood, the Carrier Wi-Fi-CMI AC runs on **Tuya** hardware. Instead of talking in English ("set temp to 24"), the AC exposes 31 numbered settings called **Data Points (DPs)**—like DP `1` for power, DP `2` for target temperature, and DP `113` for the front LED display.

This codebase wraps those 31 raw Data Points in three layers:

```text
  You (Terminal or Python)
           │
           ▼
   ac_controller/cli.py        ◄── Parses your terminal command (`on`, `off`, `set`, `status`)
           │
           ▼
   ac_controller/client.py     ◄── Talks to Tuya Cloud, handles retries & hardware delays
           │
           ├──► ac_controller/dps.py   ◄── Translates friendly names (`temp`) -> DP rules & checks types
           │
           ▼
   Tuya Cloud OpenAPI (v1.0 + v2.0)
```

---

## 2. Walkthrough: What Happens When You Run a Command

Suppose you run:

```powershell
.\.venv\Scripts\python.exe -m ac_controller.cli on --temp 25 --louver-steps 1
```

Here is the exact journey that command takes through the code:

### Step 1: Parsing the Command (`ac_controller/cli.py`)
1. Python runs `main()` in `ac_controller/cli.py`.
2. `build_parser()` sets up the subcommands (`status`, `list-dps`, `on`, `off`, `step`, `set`), each inheriting `--json` from a shared `sub_common` parent parser.
3. If you ran `list-dps`, it prints the 31 DPs from `dps.py` and exits right away without making any network calls.
4. For any real AC command, `cli.py` creates a `CarrierAC()` instance and calls the matching method (here, `ac.turn_on(...)`).

### Step 2: Lazy Configuration (`ac_controller/client.py`)
`CarrierAC.__init__()` calls `load_dotenv()` to load your `.env` file and stores your device ID and Tuya Cloud keys. It **does not** connect to anything yet—the `tinytuya.Cloud` client is created lazily in `_get_cloud()` the first time you read or send a command.
- It also accepts a `cloud_client` argument so unit tests can pass a fake object without touching the real AC.

### Step 3: Validating & Translating Names (`ac_controller/dps.py`)
Before *any* command goes over the network, `client.py` sends every key/value pair through `dps.py`:

1. **`resolve_dp_code(name)`** lets you use friendly aliases instead of remembering internal Tuya names (for example, `temp` -> `temp_set`, `fan` -> `windspeed`, `led` -> `digit_light`, `switch`/`power` -> `Power`, `vertical_swing` -> `vertical_shake`).
2. **`DPSpec.coerce(value)`** enforces the hardware rules for that DP:
   - Blocks writes to read-only DPs like `environment_temp` (room temp) or `power_consumption`.
   - Normalizes booleans (`"true"`, `"on"`, `"yes"`, `1` -> `True`).
   - Checks temperature bounds (`16`–`31` °C) and enum strings (e.g., `windspeed` must be `"1"`–`"4"`).
   - Raises a clear `ValueError` immediately if something is out of range, instead of letting the AC silently ignore it.

> Want to see all 31 Data Points without reading `dps.py`? Run `python -m ac_controller.cli list-dps`.

### Step 4: Reading vs. Sending (Why Cloud Is Split in Two)

#### When you read state (`ac.get_status()`):
It makes **two** Tuya Cloud API calls:
1. `GET /v1.0/devices/{id}` just to check whether the AC is `online`.
2. `GET /v2.0/cloud/thing/{id}/shadow/properties` to fetch all 31 DPs. *(Why v2.0? Tuya's older v1.0 status endpoint hides 26 of the 31 features and only shows basic power/temp/mode/fan.)*

Then `ACState.from_properties()` cleans up hardware quirks (dividing raw `power_consumption` by `100.0` to give kWh, and turning `"1"`/`"0"` swing strings into booleans) and returns an immutable (`@dataclass(frozen=True)`) `ACState` object so a status snapshot can't be accidentally modified after it's captured.

#### When you send changes (`ac.set_properties()`):
`set_properties()` wraps `_send_cloud()` in a retry loop (default: 3 attempts with exponential backoff) and raises `CarrierACError` if all retries fail.

`_send_cloud()` splits your update across **two different Tuya Cloud endpoints** because Tuya separates standard controls from custom Thing Model controls:
1. **Core 4 controls** (`Power`—renamed to `switch` for v1.0—plus `temp_set`, `mode`, `windspeed`) go to `cloud.sendcommand()` (`/v1.0/iot-03/devices/{id}/commands`).
2. **Everything else** (`digit_light`, `step`, `eco`, `flexicool`, timers, etc.) goes to `POST /v2.0/cloud/thing/{id}/shadow/properties/issue`, with `"properties"` serialized as a **compact JSON string** (that specific Tuya endpoint rejects a nested JSON object).

### Step 5: Hardware Delays & Quirks (`turn_on`, `turn_off`, `step_louver`)
Because our example command was `on --temp 25 --louver-steps 1`, `turn_on()` doesn't just send one command and exit—it orchestrates a timed sequence:

1. **Power + settings first:** Sends `Power=True` and `temp_set=25` together via `set_state()`.
2. **Wait 16 seconds (`post_on_delay_s=16.0`):** On every power transition (`OFF -> ON` or `ON -> OFF`), the AC's microcontroller resets `digit_light` back to `True` and displays `"CL"` on the indoor panel for ~15 seconds. If you send `digit_light=False` immediately, the startup routine overwrites it. Waiting 16s lets `"CL"` finish, then `turn_on()` sends `digit_light=False` (default `--no-led`) to turn off both the temperature digits and the Wi-Fi indicator LED.
   - *Why `xled` is `None` by default:* Sending `xled` caused extra beeps on this unit with no visible LED change, so `turn_on()` omits it unless you explicitly pass `--xled` / `--no-xled`.
3. **Wait 0.7s, then step the louver:** This AC doesn't have an "angle = 1..5" setting. Instead, it has a pulse DP (`step=True`) that nudges the vent blade one notch each time you trigger it. `step_louver()` pulses `step=True` with a `0.7s` pause between pulses so each step registers cleanly.

Similarly, `turn_off()` sends `Power=False`, waits **2 seconds** (`post_off_delay_s=2.0`), and re-sends `digit_light=False` so the Wi-Fi indicator LED doesn't stay glowing in standby.

---

## 3. Hardware Beep Rules (Good to Know Before Automating)

This Carrier model has **no buzzer-mute DP** (`mute=True` only switches the fan to ultra-quiet mode). Instead, whether the AC beeps depends on `digit_light`:

- **Always beeps (cannot be silenced over Wi-Fi):**
  - Turning power **ON** or **OFF** (`on`, `off`, `Power=true/false`) triggers a power beep and resets `digit_light=True`.
  - Sending `digit_light=False` (`led=false`) to turn the display/Wi-Fi LED off beeps once.
  - Because `on` (default `--no-led`) and `off` (default `--keep-leds-off`) each toggle `Power` and then send `digit_light=False`, they normally beep **twice**.
- **Completely silent (`0` beeps):**
  - Once `DigitLED` is already `False` (`status` shows `DigitLED=False`), **do not** include `led=false` again. Changing temperature (`set temp=26`), fan speed (`set fan=2`), moving the louver (`step --count 1`), or setting hardware timers (`count_on` / `count_off`) makes **zero sound**.

---

## 4. Setup & Daily Usage

### Prerequisites & Installation
- Python 3.10+
- AC paired in the **Smart Life** mobile app and linked to a **Tuya IoT Platform** Cloud Project (`https://iot.tuya.com` -> Cloud -> Development).

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
Copy-Item .env.example .env
```

Fill in `.env`:

| Variable | Needed For | What It Is |
| :--- | :--- | :--- |
| `TUYA_REGION` | Cloud | Tuya data center (`in`, `us`, `eu`, etc.). Default: `in`. |
| `TUYA_ACCESS_ID` | Cloud | Client ID / Access ID from your Tuya Cloud project. |
| `TUYA_ACCESS_SECRET` | Cloud | Client Secret / Access Secret from your Tuya Cloud project. |
| `TUYA_DEVICE_ID` | Cloud & Recon | Your AC's Tuya Device ID. |
| `TUYA_LOCAL_IP` | Recon only (`probe_all_dps.py`) | Optional AC LAN IP for local diagnostic probing. |

### Run the Offline Tests
`tests/test_client.py` mocks `tinytuya.Cloud`, so you can verify everything without touching your AC:

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

### CLI Cheat Sheet

Common flag accepted after any subcommand:
- `--json` (prints raw JSON instead of summary text)

```powershell
# Read current AC state (or see all 31 DPs)
.\.venv\Scripts\python.exe -m ac_controller.cli status
.\.venv\Scripts\python.exe -m ac_controller.cli status --json
.\.venv\Scripts\python.exe -m ac_controller.cli list-dps

# Turn ON at 25°C, keep LEDs off after 16s startup (default), step louver once
.\.venv\Scripts\python.exe -m ac_controller.cli on --temp 25 --louver-steps 1

# Turn ON with full options and LEDs kept on
.\.venv\Scripts\python.exe -m ac_controller.cli on --temp 24 --mode cold --fan 3 --mute --led

# Turn OFF and blank the standby Wi-Fi LED after 2s (default)
.\.venv\Scripts\python.exe -m ac_controller.cli off
# Turn OFF with 1 beep (leaves standby Wi-Fi LED on)
.\.venv\Scripts\python.exe -m ac_controller.cli off --no-keep-leds-off

# Move louver without changing anything else
.\.venv\Scripts\python.exe -m ac_controller.cli step --count 2

# Set any writable DP or alias directly (silent when DigitLED is already False)
.\.venv\Scripts\python.exe -m ac_controller.cli set temp=26 fan=2
.\.venv\Scripts\python.exe -m ac_controller.cli set eco=true flexicool=FC2 count_off=60
.\.venv\Scripts\python.exe -m ac_controller.cli set led=false
```

**Common `on` flags:** `--temp <16-31>`, `--mode {auto,cold,hot,wet,wind}`, `--fan {1,2,3,4}` (`1`=low, `2`=med, `3`=high, `4`=auto), `--louver-steps <N>`, `--led` / `--no-led` (default `--no-led`), `--xled` / `--no-xled` (default omitted), `--mute` / `--no-mute`, `--delay <seconds>` (default `16.0`).

**Common `off` flags:** `--keep-leds-off` / `--no-keep-leds-off` (default `--keep-leds-off`), `--delay <seconds>` (default `2.0`).

### Using `CarrierAC` in Python

`ac_controller/__init__.py` re-exports `CarrierAC`, `ACState`, `CarrierACError`, `DPSpec`, `DP_BY_CODE`, and `DP_BY_ID`:

```python
from ac_controller import CarrierAC

ac = CarrierAC()  # reads .env automatically

state = ac.get_status()
print(state.power, state.temp_set, state.temp_current)

# Power on (beeps), blank LEDs after 16s (beeps), then step louver silently
ac.turn_on(temp_c=25, mode="cold", fan_speed="4", digit_light=False, louver_steps=1)

# Silent updates while DigitLED=False
ac.set_state(temp_c=26, fan_speed="2")
ac.step_louver(1)

# Power off and blank standby Wi-Fi LED
ac.turn_off(keep_leds_off=True)
```

---

## 5. What the `recon/` Folder Is

The `recon/` directory contains the one-off diagnostic and reverse-engineering scripts used to figure out that this AC uses Tuya instead of Midea (`discover_ac.py`, `iphone_mitm_logger.py`, `inspect_capture.py`, `extract_tuya_bmp.py`) and to inspect its Cloud/LAN payloads.

Most of them are historical, except two that remain useful if your AC's IP, `local_key`, or DP schema ever changes:

```powershell
# Re-read full Cloud v2.0 Thing Model + current properties + LAN status
.\.venv\Scripts\python.exe recon\probe_all_dps.py

# Check basic Tuya Cloud v1.0 device list, functions, and local key
.\.venv\Scripts\python.exe recon\tuya_cloud_probe.py
```

Raw outputs and APK/MITM captures live in `recon/captures/` (which is `.gitignore`d because it contains secrets like `local_key` and `device_id`).
