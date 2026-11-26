# Architecture

> **Maintenance Rule:** Keep this file updated whenever anything changes in the repository (new modules, Data Points, CLI flags, transport behavior, tests, or dependencies).

## Overview

`ac_controller` is a Python package and CLI that controls a **Carrier Wi-Fi-CMI** air conditioner (Tuya OEM product `ce7qqw1tuudhos3q`, category `kt`). It abstracts the AC's 31 hardware Data Points (DPs) behind a unified API supporting two transports:

- **Cloud (`--via cloud`, default):** Tuya IoT Cloud OpenAPI (`tinytuya.Cloud`) using a hybrid v1.0 + v2.0 routing path. Works from anywhere (including CI/cloud runners).
- **Local LAN (`--via local`):** Direct encrypted LAN communication over Tuya protocol `v3.4` (`tinytuya.Device`), with optional UDP discovery and cloud `local_key` fallback.
- **Auto (`--via auto`):** Uses Local LAN when `TUYA_LOCAL_IP` and either `TUYA_LOCAL_KEY` or cloud credentials are present; otherwise falls back to Cloud.

## Repository Layout

```text
.
├── ac_controller/
│   ├── __init__.py          # Public package exports
│   ├── dps.py               # Hardware Data Point (DP) schema, aliases, coercion
│   ├── client.py            # CarrierAC client, ACState snapshot, Cloud/LAN routing
│   └── cli.py               # Argparse CLI entry point (`python -m ac_controller.cli`)
├── tests/
│   └── test_client.py       # Unit tests (mocked Cloud/LAN clients, DP schema, CLI)
├── recon/                   # Protocol discovery & Tuya diagnostic scripts
│   ├── discover_ac.py       # LAN port scan (6444/6668), Midea & Tuya UDP probes, ARP
│   ├── iphone_mitm_logger.py# mitmproxy addon used to identify CMI cloud hosts
│   ├── inspect_capture.py   # Pretty-printer/filter for mitm_traffic.jsonl
│   ├── extract_tuya_bmp.py  # Pure-Python key extractor for APK assets/t_s.bmp
│   ├── tuya_cloud_probe.py  # Queries Cloud v1.0 devices, functions, dps, status
│   ├── probe_all_dps.py     # Queries Cloud v2.0 thing model, shadow props, LAN status
│   └── captures/            # Gitignored raw recon artifacts (APK, logs, JSON dumps)
├── .env.example             # Template for Tuya Cloud & Local LAN env vars
├── .gitignore               # Excludes .env, .venv, recon/captures/, raw dumps
├── requirements.txt         # Runtime & recon dependencies
├── architecture.md          # Codebase architecture (this file)
├── lessons-learned.md       # Hardware quirks & reverse-engineering findings
└── user-guide.md            # Setup instructions and CLI/Python usage guide
```

## Module Details

### 1. Public Exports (`ac_controller/__init__.py`)

Re-exports the primary symbols:
- `ACState`, `CarrierAC`, `CarrierACError`, `TransportMode` (from `client.py`)
- `DP_BY_CODE`, `DP_BY_ID`, `DPSpec` (from `dps.py`)

---

### 2. Hardware Data Point Schema (`ac_controller/dps.py`)

Defines the validated contract between caller inputs and raw Tuya DPs:

- **`DPSpec` (frozen dataclass):** Stores `dp_id`, `code`, `dp_type` (`"bool"`, `"value"`, `"enum"`, `"bitmap"`), `writable`, `description`, `min_val`, `max_val`, `choices`, and `scale`.
  - `coerce(raw)` enforces writability (`ValueError` on read-only DPs), normalizes booleans (`True`/`False`, `0`/`1`, `"true"`/`"false"`, `"yes"`/`"no"`, `"on"`/`"off"`), rounds numeric `"value"` inputs and checks `min_val`/`max_val`, and validates `"enum"` strings against `choices`.
- **`DP_SPECS` (31 DPs total):**
  - **Standard DPs:** `1` (`Power`, bool), `2` (`temp_set`, 16–31), `4` (`mode`: `auto|cold|hot|wet|wind`), `5` (`windspeed`: `1|2|3|4`), `20` (`Fault`, RO bitmap).
  - **Extended CMI DPs (`101`–`126`):** `101` `temp_unit`, `102` `clear_power_consum`, `103` `turbo`, `104` `eco`, `105` `children_clock`, `106` `sleep`, `107` `health`, `108` `mute`, `109` `environment_temp` (RO, -40..100), `110` `count_on` (0..1440 min), `111` `type` (RO, `1|2`), `112` `power_consumption` (RO, `scale=2` -> kWh), `113` `digit_light`, `114` `vertical_shake` (`0|1`), `115` `horizontal_shake` (`0|1`), `116` `mildew_prevent`, `117` `ele_heat`, `118` `auto_clean`, `119` `count_off` (0..1440 min), `120` `Fault2` (RO bitmap), `121` `flexicool` (`FC0..FC5`), `122` `followme`, `123` `selfclean`, `124` `step`, `125` `xled`, `126` `plasma`.
- **Lookups & Aliases:**
  - `DP_BY_CODE` (`dict[str, DPSpec]`) and `DP_BY_ID` (`dict[int, DPSpec]`).
  - `CODE_ALIASES`: maps friendly names (`switch`/`power` -> `Power`, `temp` -> `temp_set`, `fan` -> `windspeed`, `led`/`display` -> `digit_light`, `vertical_swing` -> `vertical_shake`, `horizontal_swing` -> `horizontal_shake`).
  - `resolve_dp_code(name)`: checks `CODE_ALIASES`, exact canonical names, and case-insensitive matches.

---

### 3. Controller & Transport Routing (`ac_controller/client.py`)

- **`CarrierACError(RuntimeError)`:** Unified exception raised for missing credentials, failed API/LAN calls, or exhausted retries.
- **`ACState` (frozen dataclass):** Normalized snapshot returned by `get_status()`.
  - `from_properties(props, online=...)` converts `power_consumption` (`raw / 100.0`, rounded to 2 decimals) into `power_consumption_kwh`, converts `"1"`/`"0"` swing enums into `vertical_swing`/`horizontal_swing` booleans, and retains the full `raw_properties` map.
- **`CarrierAC`:**
  - **Configuration (`__init__`):** Loads `.env` via `python-dotenv`, reads explicit kwargs with environment variable fallbacks (`TUYA_DEVICE_ID`, `TUYA_REGION` default `"in"`, `TUYA_ACCESS_ID`, `TUYA_ACCESS_SECRET`, `TUYA_LOCAL_IP`, `TUYA_LOCAL_KEY`, `TUYA_LOCAL_VERSION` default `3.4`), and accepts injected `cloud_client` / `local_device` mocks for testing.
  - **Lazy Connections:**
    - `_get_cloud()` creates a `tinytuya.Cloud` client and raises on `cloud.error`.
    - `_get_local()` optionally scans the LAN (`tinytuya.deviceScan`) when `TUYA_LOCAL_IP` is unset, optionally fetches the local key from `cloud.getdevices()` when `TUYA_LOCAL_KEY` is unset, and initializes a `tinytuya.Device(..., version=self.local_version)` with a 5s socket timeout.
  - **Status Reads (`get_status()`):**
    - `_get_cloud_status()`: calls `GET /v1.0/devices/{device_id}` for `online` status and `GET /v2.0/cloud/thing/{device_id}/shadow/properties` for all 31 DP values.
    - `_get_local_status()`: calls `dev.status()` and maps stringified DP IDs through `DP_BY_ID`.
  - **Command Execution (`set_properties(properties, retries=3, backoff_s=1.0)`):**
    - Validates/coerces all keys through `resolve_dp_code` and `DPSpec.coerce`.
    - Retries transient failures with exponential backoff (`backoff_s * 2 ** (attempt - 1)`).
    - `_send_cloud(validated)` splits updates into two API calls because Tuya separates standard instructions from custom Thing Model properties:
      1. Keys in `V1_STANDARD_CODES` (`Power`->`switch`, `temp_set`, `mode`, `windspeed`) go to `cloud.sendcommand(device_id, {"commands": ...})` (`/v1.0/iot-03/devices/{id}/commands`).
      2. All remaining keys go to `POST /v2.0/cloud/thing/{device_id}/shadow/properties/issue` with `"properties"` serialized as a compact JSON string.
    - `_send_local(validated)` maps each code to `str(DP_BY_CODE[code].dp_id)` and calls `dev.set_multiple_values(dp_payload)`.
  - **High-Level Operations:**
    - `set_state(...)`: Keyword-only helper building an atomic DP payload.
    - `step_louver(steps=1, delay_s=0.7)`: Sends `{"step": True}` `steps` times with `delay_s` between pulses.
    - `turn_on(..., digit_light=False, xled=None, louver_steps=0, post_on_delay_s=16.0)`: Sends power + climate settings first, sleeps `post_on_delay_s` so firmware power-on initialization (including the 15s `"CL"` startup display) finishes, sends `digit_light`/`xled` follow-up (preventing firmware reset from leaving LEDs on), then waits `0.7s` and runs `step_louver()` if `louver_steps > 0`.
    - `turn_off(keep_leds_off=True, post_off_delay_s=2.0)`: Sends `Power=False`, sleeps `post_off_delay_s`, and re-sends `{"digit_light": False}` in standby to turn off the Wi-Fi indicator LED.

---

### 4. Command-Line Interface (`ac_controller/cli.py`)

- Built with `argparse` using shared parent parsers (`sub_common` + top-level `_add_common_flags`) so `--via {cloud,local,auto}` and `--json` work either before or after the subcommand (`resolve_common_flags()`).
- Subcommands: `status`, `list-dps`, `on` (supports `--temp`, `--mode`, `--fan`, `--louver-steps`, `--led/--no-led`, `--xled/--no-xled`, `--mute/--no-mute`, `--delay`), `off` (supports `--keep-leds-off/--no-keep-leds-off`, `--delay`), `step` (`--count`), and `set` (`key=value ...`).
- Returns exit code `0` on success (`raise SystemExit(main(sys.argv[1:]))`).

---

### 5. Recon Scripts (`recon/`) & Tests (`tests/`)

| File | Purpose |
| :--- | :--- |
| `recon/discover_ac.py` | Phase 1 async LAN probe: TCP port scan (`6444` Midea, `6668` Tuya), `msmart-ng` & `midea-local` discovery, Tuya UDP `6666/6667` listener, and Windows `arp -a` dump. |
| `recon/iphone_mitm_logger.py` | `mitmproxy` addon filtering OS noise and logging HTTP/HTTPS requests plus TLS handshake failures (`tls_failed_client`). |
| `recon/inspect_capture.py` | Reads `recon/captures/mitm_traffic.jsonl` and prints non-noise entries. |
| `recon/extract_tuya_bmp.py` | Ports Tuya's `read_keys.c` polynomial solver to extract OEM `app_key` values from Android `assets/t_s.bmp`. |
| `recon/tuya_cloud_probe.py` | Queries `tinytuya.Cloud` device list, v1.0 functions, DPS spec, and status. |
| `recon/probe_all_dps.py` | Queries Cloud v2.0 `shadow/properties`, `model`, v1.0 device info, and Local LAN `status()`. |
| `tests/test_client.py` | 6 unit tests covering DP coercion/aliases/errors, mocked Cloud v1.0+v2.0 routing, mocked Local LAN `status`/`turn_off`, retry failures, and CLI flag resolution. |

## Dependencies (`requirements.txt`)

- `tinytuya>=1.15.0` — Tuya Cloud API signing/requests and Local LAN v3.4 encryption.
- `python-dotenv>=1.0.1` — `.env` credential loading.
- `pycryptodome>=3.20.0` — AES/crypto dependency used by Tuya LAN protocol.
- `httpx>=0.27.0` — HTTP client dependency from recon/tooling.
- `tuya-mobile>=1.2.0` — Tuya mobile recon dependency.
