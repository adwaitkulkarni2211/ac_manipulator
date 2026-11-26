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

4. **Cloud commands require hybrid v1.0 + v2.0 routing:**
   - Core controls (`Power`, `temp_set`, `mode`, `windspeed`) work via **v1.0** `sendcommand` (where `Power` DP 1 is named `switch`).
   - Extended controls (`digit_light`, `step`, `flexicool`, `mute`, timers, etc.) must be dispatched via **v2.0** `POST /v2.0/cloud/thing/{id}/shadow/properties/issue`.
   - The v2.0 `shadow/properties/issue` payload requires `"properties"` to be a **JSON-encoded string** (e.g., `'{"digit_light":false}'`), not a nested JSON dict.

5. **Data type and naming mismatches across Tuya schemas:**
   - `Power` (`1`) in v2.0 Thing Model == `switch` in v1.0 commands/status.
   - `environment_temp` (`109`, read-only) in v2.0 == `temp_current` in v1.0 status.
   - `vertical_shake` (`114`) and `horizontal_shake` (`115`) expect **enum strings** `"0"` or `"1"`, not booleans.
   - `windspeed` (`5`) expects string enums `"1"` (low), `"2"` (med), `"3"` (high), `"4"` (auto).
   - `power_consumption` (`112`) is an integer scaled by `10^2` (`scale=2`), so divide by `100.0` to get kWh.
   - Thing Model `model` metadata listed `temp_set` as `17..30`, while v1.0 `functions`/`mapping` reported `16..31` °C; `dps.py` validates `16..31`.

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

---

## 4. Networking, Security & Future Automation Notes

11. **Certificate pinning & network sandboxing during recon:**
    - Many iOS apps use TLS pinning (`recon/captures/mitm_tls_errors.jsonl`), and sandboxed shells on Windows block LAN sockets (`WSAEACCES 10013`), causing empty scans unless run on the open host LAN.
    - Keep `recon/captures/` gitignored (`.gitignore`), as raw JSON captures contain `local_key`, `device_id`, MAC addresses, and location coordinates.

12. **Future Milestone 2 (GitHub Actions scheduling caveat):**
    - Tuya Cloud commands take effect in ~1–2 seconds, but GitHub Actions `schedule` crons have `>=5`-minute granularity and variable queue delays. Exact-minute triggers ("turn off in 30 minutes", "on at 3:00 AM") will benefit from an exact-time webhook trigger or polling design when building Milestone 2.
