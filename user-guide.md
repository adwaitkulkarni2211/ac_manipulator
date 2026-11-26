# User Guide

Control your **Carrier Wi-Fi-CMI** AC from the terminal or Python via **Tuya Cloud** (default, works from anywhere) or **Local LAN** (home Wi-Fi).

---

## 1. Setup

### Prerequisites
- Python 3.10+
- Your AC paired with the **Smart Life** mobile app and linked to a **Tuya IoT Platform** Cloud Project (`https://iot.tuya.com` -> Cloud -> Development).

### Install Dependencies
```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

### Configure Environment Variables
Copy `.env.example` to `.env` and fill in your credentials:
```powershell
Copy-Item .env.example .env
```

| Variable | Required For | Description |
| :--- | :--- | :--- |
| `TUYA_REGION` | Cloud | Tuya data center region (e.g., `in` for India, `us`, `eu`). Default: `in`. |
| `TUYA_ACCESS_ID` | Cloud | Access ID / Client ID from Tuya IoT Cloud Project. |
| `TUYA_ACCESS_SECRET` | Cloud | Access Secret / Client Secret from Tuya IoT Cloud Project. |
| `TUYA_DEVICE_ID` | Cloud & Local | Your AC's Tuya Device ID. |
| `TUYA_LOCAL_IP` | Local (optional) | AC LAN IP address (auto-scanned on LAN if blank). |
| `TUYA_LOCAL_KEY` | Local (optional) | Device local key (auto-fetched from Cloud if blank and Cloud keys are set). |
| `TUYA_LOCAL_VERSION` | Local (optional) | Tuya LAN protocol version. Default: `3.4`. |

### Verify Setup (Offline Unit Tests)
```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

---

## 2. CLI Commands

Run commands from the repo root using:
```powershell
.\.venv\Scripts\python.exe -m ac_controller.cli <command> [options]
```

### Global Flags (work before or after `<command>`)
- `--via {cloud,local,auto}` — Transport path (default: `cloud`).
- `--json` — Print raw JSON output instead of human-readable text.

### Why Some Commands Still Beep (Hardware Behaviour)

This Carrier AC model has **no buzzer-mute Data Point** in firmware (`--mute` only sets quiet fan speed, not the piezo buzzer). Instead, buzzer sound depends on the LED state (`digit_light`):

- **Always beeps (cannot be muted via Wi-Fi/Cloud):**
  - Turning power **ON** or **OFF** (`on`, `off`, `Power=true/false`) — triggers a firmware power beep and automatically turns LEDs back ON (`digit_light=True`).
  - Toggling **`digit_light=False` (`led=false`)** — turning the display/Wi-Fi LED off beeps once.
  - Because `on` (with default `--no-led`) and `off` (with default `--keep-leds-off`) each send a `Power` command followed by `digit_light=False`, they normally beep **twice**.
- **Completely silent (0 beeps):**
  - Any adjustment **after** `DigitLED` is already `False` (`status` shows `DigitLED=False`) and **without** changing `Power` or sending `led=false`:
    - Changing temperature (`set temp=26`)
    - Changing fan speed (`set fan=2`)
    - Moving the louver (`step --count 1`)
  - Example silent workflow once the AC is running:
    ```powershell
    # 1. Turn display + Wi-Fi LED off once (this step beeps once):
    .\.venv\Scripts\python.exe -m ac_controller.cli set led=false

    # 2. All following adjustments while DigitLED=False make ZERO beep:
    .\.venv\Scripts\python.exe -m ac_controller.cli set temp=26
    .\.venv\Scripts\python.exe -m ac_controller.cli step --count 1
    ```

---

### `status` — Read current AC state
```powershell
.\.venv\Scripts\python.exe -m ac_controller.cli status
.\.venv\Scripts\python.exe -m ac_controller.cli status --via local --json
```
Shows online state, power, target & room temperature, mode, fan speed, LED state (`DigitLED`, `XLed`), mute, swing, FlexiCool mode, and cumulative energy usage (`kWh`).

---

### `list-dps` — Inspect all 31 supported Data Points
```powershell
.\.venv\Scripts\python.exe -m ac_controller.cli list-dps
```
Lists every DP ID, read/write flag (`RW`/`RO`), code name, type, valid range or enum options, and description.

---

### `on` — Turn the AC ON (LEDs off by default)
```powershell
# Turn ON at 25°C, keep LED display off (default), and step louver once
.\.venv\Scripts\python.exe -m ac_controller.cli on --temp 25 --louver-steps 1

# Full options example
.\.venv\Scripts\python.exe -m ac_controller.cli on --temp 24 --mode cold --fan 3 --mute --led
```

| Flag | Description | Default |
| :--- | :--- | :--- |
| `--temp <16-31>` | Target temperature in °C | Unchanged |
| `--mode <choice>` | `auto`, `cold`, `hot`, `wet`, `wind` | Unchanged |
| `--fan <1\|2\|3\|4>` | `1`=low, `2`=med, `3`=high, `4`=auto | Unchanged |
| `--louver-steps <N>` | Pulse the louver vent step `N` times after power-on | `0` |
| `--led` / `--no-led` | Keep indoor digit + Wi-Fi LED on or off (`digit_light`) | `--no-led` (`False`) |
| `--xled` / `--no-xled` | Toggle secondary `xled` DP (omitted by default to avoid extra beeps) | `None` |
| `--mute` / `--no-mute` | Enable/disable ultra-quiet fan mode | `None` |
| `--delay <seconds>` | Wait time after power-on before sending `digit_light` (lets 15s `"CL"` startup banner finish) | `16.0` |

> **Note on beeps & `"CL"` startup display:** `on` sends `Power=True` (1st beep, resets LEDs ON), waits `--delay` seconds (`16.0`s by default) so the AC's ~15s `"CL"` startup display finishes, and then sends `digit_light=False` (2nd beep, turning LEDs back off). Once `digit_light` is off, `--louver-steps` and any later `set`/`step` commands run silently. Increase `--delay` further if `--no-led` still fires too early on your unit.

---

### `off` — Turn the AC OFF cleanly
```powershell
# Power off and suppress the standby Wi-Fi LED (default; beeps twice: off + LED blank)
.\.venv\Scripts\python.exe -m ac_controller.cli off

# Power off without sending the post-off LED blanking command (1 beep; Wi-Fi LED stays on)
.\.venv\Scripts\python.exe -m ac_controller.cli off --no-keep-leds-off
```

| Flag | Description | Default |
| :--- | :--- | :--- |
| `--keep-leds-off` / `--no-keep-leds-off` | Waits and sends `digit_light=False` after power-off so the Wi-Fi LED stays off in standby | `--keep-leds-off` (`True`) |
| `--delay <seconds>` | Delay before sending standby `digit_light=False` | `2.0` |

---

### `step` — Move the louver / vent blade
```powershell
.\.venv\Scripts\python.exe -m ac_controller.cli step --count 2
```
Pulses the `step` DP `--count` times (`0.7s` between steps) to increment the louver position. Silent when `digit_light` is off.

---

### `set` — Set any writable Data Point directly
```powershell
# Silent changes once DigitLED is already False (do NOT include led=false here or it will beep)
.\.venv\Scripts\python.exe -m ac_controller.cli set temp=26 fan=2
.\.venv\Scripts\python.exe -m ac_controller.cli set eco=true flexicool=FC2
.\.venv\Scripts\python.exe -m ac_controller.cli set count_off=60

# Turn display/Wi-Fi LED off (beeps once, after which future set/step commands are silent)
.\.venv\Scripts\python.exe -m ac_controller.cli set led=false
```
Accepts `key=value` pairs using canonical DP codes or friendly aliases:
- `switch` / `power` -> `Power`
- `temp` -> `temp_set`
- `fan` -> `windspeed`
- `led` / `display` -> `digit_light`
- `vertical_swing` -> `vertical_shake` (`"0"` or `"1"`)
- `horizontal_swing` -> `horizontal_shake` (`"0"` or `"1"`)

---

## 3. Using `CarrierAC` in Python Scripts

```python
from ac_controller import CarrierAC

ac = CarrierAC(transport="cloud")  # loads credentials from .env automatically

state = ac.get_status()
print(state.power, state.temp_set, state.temp_current)

# Power on (beeps), turn off LED after 16.0s (beeps), then step louver silently
ac.turn_on(temp_c=25, mode="cold", fan_speed="4", digit_light=False, louver_steps=1)

# Silent changes afterward while DigitLED=False
ac.set_state(temp_c=26, fan_speed="2")
ac.step_louver(1)

# Power off and turn off standby Wi-Fi LED
ac.turn_off(keep_leds_off=True)
```

---

## 4. Diagnostic Tools (`recon/`)

If your device IP, network, or DPs ever change:
```powershell
# Re-read full Cloud v2.0 schema + current properties + LAN status
.\.venv\Scripts\python.exe recon\probe_all_dps.py

# Check basic Tuya Cloud v1.0 metadata and local key
.\.venv\Scripts\python.exe recon\tuya_cloud_probe.py
```
