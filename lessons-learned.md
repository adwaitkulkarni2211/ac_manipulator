# Lessons Learned

Key findings from protocol reverse-engineering, Cloud API probing, and live hardware testing on the **Carrier Wi-Fi-CMI** AC (`ce7qqw1tuudhos3q`).

---

## 1. Platform & Protocol Identification

1. **Carrier Wi-Fi-CMI uses Tuya, not Midea M-Smart:**
   - Initial assumptions that Carrier Wi-Fi ACs speak Midea's M-Smart protocol failed: `msmart-ng`, `midea-local`, and TCP port `6444` scans returned zero results (`recon/captures/discovery_report.json`).
   - Capturing traffic from the official iPhone *Carrier Wi-Fi-CMI* app via `mitmproxy` (`recon/iphone_mitm_logger.py`) revealed traffic to Tuya's India endpoint (`a1-in.iotbing.com`), and inspecting the Android APK revealed Tuya security assets (`assets/t_s.bmp`, `libthing_security.so`).

2. **Pairing with the official Smart Life app is the cleanest unlock:**
   - Branded OEM Tuya apps use OEM-specific AppIDs/keys and certificate/signing gates, which cannot directly share devices with a custom Tuya IoT developer project.
   - Re-pairing the AC into the standard **Smart Life** app and linking that account in the **Tuya IoT Platform** (`in` / India region) immediately granted official Cloud API credentials (`TUYA_ACCESS_ID` / `TUYA_ACCESS_SECRET`) and revealed the unit's `local_key` for Local LAN v3.4.
   - This avoids brittle mobile-app session spoofing and works cleanly from remote servers like GitHub Actions.

---

## 2. Tuya Cloud API & Thing Model Discoveries

3. **v1.0 endpoints hide most hardware features:**
   - Standard v1.0 `getstatus()` / `/v1.0/devices/{id}` only returned **5 basic codes**: `switch`, `temp_set`, `mode`, `windspeed`, and `temp_current`.
   - Querying `/v2.0/cloud/thing/{id}/model` and `/v2.0/cloud/thing/{id}/shadow/properties` (`recon/probe_all_dps.py`) uncovered all **31 hardware Data Points** (`1, 2, 4, 5, 20` plus custom DPs `101–126`), including `digit_light` (113), `step` (124), `vertical_shake` (114), `horizontal_shake` (115), `mute` (108), `flexicool` (121), `power_consumption` (112), `count_on` (110), and `count_off` (119).

4. **Cloud v2.0 Thing Model endpoints handle everything (`is_online`, status, and all writable DPs):**
   - `GET /v2.0/cloud/thing/{id}` returns `"is_online"` (replacing `GET /v1.0/devices/{id}`), and `GET /v2.0/cloud/thing/{id}/shadow/properties` returns all 31 DPs.
   - Live tests confirmed `POST /v2.0/cloud/thing/{id}/shadow/properties/issue` accepts standard controls (`temp_set`, `windspeed`, `mode`; `Power` is also `accessMode: "rw"` in the same service) as well as extended controls (`digit_light`, `step`, `flexicool`, `mute`, timers, etc.)—no v1.0 `sendcommand` split is needed (`tinytuya.Cloud` still uses `/v1.0/token?grant_type=1` internally for OAuth).
   - The v2.0 `shadow/properties/issue` payload requires `"properties"` to be a **JSON-encoded string** (e.g., `'{"digit_light":false}'`), not a nested JSON dict.

5. **Data type, naming, and range quirks across Tuya schemas:**
   - `Power` (`1`) in v2.0 Thing Model == `switch` in v1.0 commands/status.
   - `environment_temp` (`109`, read-only) in v2.0 == `temp_current` in v1.0 status.
   - `vertical_shake` (`114`) and `horizontal_shake` (`115`) expect **enum strings** `"0"` or `"1"`, not booleans.
   - `windspeed` (`5`) expects string enums `"1"` (low), `"2"` (med), `"3"` (high), `"4"` (auto).
   - `power_consumption` (`112`) is an integer scaled by `10^2` (`scale=2`), so divide by `100.0` to get kWh.
   - v1.0 `functions`/`mapping` reported `temp_set` as `16..31` °C, while v2.0 Thing Model reported `17..30` °C. Live tests sending `16` and `31` via **both** v1.0 `sendcommand` and v2.0 `shadow/properties/issue` returned `success: true` while leaving `temp_set` unchanged—confirming the physical unit's actual range is **`17..30` °C**; `dps.py` enforces `17..30`.

---

## 3. Physical Hardware Behaviour (Live Tested)

6. **`digit_light` (DP 113) controls both the temperature digits and the Wi-Fi LED:**
   - Setting `digit_light=False` turns off **both** the numeric display and the Wi-Fi indicator LED on the indoor unit.

7. **Firmware resets `digit_light=True` on every power transition (plus `"CL"` startup display):**
   - Whether turning `OFF -> ON` or `ON -> OFF`, the indoor AC board resets `digit_light` back to `True`, which caused the temperature digits or Wi-Fi LED to light back up right after power toggles.
   - Additionally, on `OFF -> ON`, the indoor display shows `"CL"` for ~15 seconds during startup, causing an earlier post-on `digit_light=False` (`1.5s` or `5.0s`) to fail or be overridden while subsequent `step` pulses still beeped.
   - **Solution (`turn_on` / `turn_off`):** Wait `16.0s` after `ON` (`post_on_delay_s=16.0`, configurable via `on --delay`) so `"CL"` clears before sending `digit_light=False`, and `2.0s` after `OFF` (`off --delay`) before sending standby `digit_light=False`. Live tests confirmed the Wi-Fi LED turns off in standby afterward.

8. **Buzzer / beep suppression rules:**
   - When `digit_light` is already `False`, subsequent `temp_set` and louver `step` commands execute with **zero beep** (and when `temp_set` updates, the digits may flash briefly before turning back off).
   - However, because `Power` transitions reset `digit_light` inside the MCU, turning the AC `ON` or `OFF` **still produces the hardware power beep**, and re-blanking `digit_light=False` after `OFF` can trigger a post-off beep. No writable DP exists on this model to mute power-transition beeps in firmware.

9. **`xled` (DP 125) vs. `digit_light` (DP 113):**
   - Sending `xled` triggered two beeps with no visible LED change on this unit. Therefore `cli.py` leaves `--xled` unset (`None`) by default during `on`.

10. **Louver control uses pulse-stepping (`step`, DP 124):**
    - Rather than setting an absolute angle (`1..5`), this unit exposes `step=True` (`124`), which physically steps the vent blade once per pulse (and `vertical_shake`/`horizontal_shake` for continuous swing). Waiting ~`0.7s` between pulses and after power-on ensures steps register reliably.

11. **Hardware timers (`count_on` DP 110 & `count_off` DP 119) — silent triggers & firmware limits:**
    - **`count_on` accepts 1-minute steps, sets silently when `digit_light=False`, and turns ON with zero beep:**
      - Setting `count_on=1` while `Power=False, digit_light=True` beeped once, persisted as `1`, and powered the unit ON after 1 minute silently (`0` beeps, digits + Wi-Fi LED ON afterward).
      - Setting `count_on=30` while `Power=False, digit_light=False` persisted as `30` (`(False, False, 30)`), stayed **silent (`0` beeps)**, and kept `digit_light=False`.
    - **`count_off` requires >= ~26–30 minutes (`30` works, `<= 25` reverts to `0`):** Live probes while `Power=True, digit_light=False` showed `1, 2, 5, 10, 15, 20, 25` all reverted to `0`, while `30 -> 30`, `45 -> 45` (not locked to 30-min multiples above 30), `60 -> 60`, and `0 -> 0`. All `count_off` updates stayed **silent** and kept `digit_light=False`. When `count_off` finishes and turns the AC off, it powers OFF with **zero beep** and resets **`digit_light=True`** in standby (requiring a post-off `digit_light=False` to turn off the Wi-Fi LED).
    - **`count_off` and `count_on` are mutually exclusive (single timer slot):** Sending `count_on=60` while `count_off=30` was active wiped `count_off` back to `0` (`(power=True, count_off=0, count_on=0)`), and sending both `{count_off: 30, count_on: 60}` together resulted in `count_off=0, count_on=60`. Therefore, for "off in 30m, on at 3am", you must arm `count_off` first, wait for it to power OFF, and only then arm `count_on`.
    - **Post-off fan run-on after sustained cooling:** After running in `cold` mode (`~17` min) and issuing `turn_off(keep_leds_off=True)`, the vent closed and LEDs went dark (`Power=False, digit_light=False`), while the indoor blower continued running (typical coil-drying fan run-on after cooling). Turning off/overriding with the physical IR remote stopped the fan and reset `digit_light=True` (turning the Wi-Fi LED back on).

---

## 4. Networking, Security & Future Automation Notes

12. **Certificate pinning & network sandboxing during recon:**
    - Many iOS apps use TLS pinning (`recon/captures/mitm_tls_errors.jsonl`), and sandboxed shells on Windows block LAN sockets (`WSAEACCES 10013`), causing empty scans unless run on the open host LAN.
    - Keep `recon/captures/` gitignored (`.gitignore`), as raw JSON captures contain `local_key`, `device_id`, MAC addresses, and location coordinates.

13. **Transient Cloud `online: false` reports:**
    - Observed `/v1.0/devices/{id}` temporarily reporting `online: false` even though the unit still responded when poked from the Smart Life app (after which Cloud immediately synced back to `online: true`). Automated schedulers should account for brief stale `online: false` reads or retry cleanly.

14. **Future Milestone 2 (GitHub Actions scheduling caveat):**
    - Tuya Cloud commands take effect in ~1–2 seconds, but GitHub Actions `schedule` crons have `>=5`-minute granularity and variable queue delays. Exact-minute triggers ("turn off in 30 minutes", "on at 3:00 AM") will benefit from an exact-time webhook trigger or polling design when building Milestone 2.
