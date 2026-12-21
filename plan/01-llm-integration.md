# Step 1: LLM Integration (Draft Requirements)

> **Status:** Draft requirements only — nothing is concrete yet.

## Goal

Convert a plain-English message (e.g., *"turn off in 30 mins and turn on at 3 am for an hour"*) into a validated, hardware-aware sequence of AC actions and scheduled timings.

---

## Requirements

### 1. Provider & Cost
- Use a free or ultra-low-cost LLM API (default target: **Google Gemini AI Studio Free Tier**, e.g. Gemini Flash via `GEMINI_API_KEY`).
- Wrap the LLM call behind a clean provider interface so switching models or providers later requires minimal changes.
- Keep prompts short and token usage minimal (zero unnecessary history or large context).

### 2. Prompt Inputs & Privacy
- Pass only safe runtime context to the LLM:
  - User's plain-English text
  - Current local date & time (with timezone, e.g., `Asia/Kolkata`)
  - High-level summary of supported AC capabilities (`temp`, `mode`, `fan`, `step`, `count_off`, `count_on`, `digit_light`) and optionally non-sensitive AC state (`power`, `digit_light`, `temp_set`).
- Never send credentials, Tuya keys, device IDs, or Telegram tokens to the LLM.

### 3. Structured Output Schema
- Force structured JSON output representing a concrete action plan rather than free-form text or raw shell commands.
- Support both:
  - **Immediate actions** (e.g., change temp, set `digit_light`, arm `count_off`).
  - **Multi-phase timed actions** with exact ISO timestamps in local timezone (e.g., Phase 1: `count_off=30`, Phase 2 at `T+31m`: `digit_light=False` then `count_on=...`, Phase 3 at `03:00:20`: `digit_light=False` then `count_off=60`, optional Phase 4 at `04:01`: `digit_light=False`).
- Include a short human-readable summary string so the bot can confirm what it understood.

### 4. Hardware-Aware Rules & Validation
- Validate all parsed outputs in Python against `ac_controller.ac.dps` limits before accepting them:
  - Respect `count_off` minimum limit (`>= 30` min; values `<= 25` are rejected by AC firmware). If the user asks for `< 30` min off-delay, either fall back to a scheduled direct `turn_off` task or warn clearly.
  - Respect `count_on` bounds (`1..1440` min, 1-minute resolution).
  - Never arm `count_on` and `count_off` simultaneously (they share one firmware timer slot; `count_on` wipes `count_off`).
  - Enforce beep-minimizing ordering: always send `digit_light=False` *before* `count_on` / `count_off` whenever LEDs are reset (`True`).
  - Account for the ~15-second `"CL"` startup window (`16s` delay) after `count_on` powers the AC on before sending `digit_light=False`.

### 5. Ambiguity, Errors & Testing
- Handle ambiguous inputs cleanly (e.g., clarify AM/PM or unsupported requests rather than guessing destructively).
- Handle HTTP `429` / transient LLM API failures with retries and clear fallback errors.
- Cover date math (midnight rollover, e.g., sending `"at 3 am"` at `11:30 PM`), schema validation, and mocked LLM responses with unit tests.
