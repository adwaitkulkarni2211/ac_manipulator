"""Command-line interface for controlling the Carrier Wi-Fi AC."""

from __future__ import annotations

import argparse
import json
import logging
import sys
import threading
from dataclasses import asdict
from pathlib import Path
from typing import Any

from .ac import CarrierAC, CarrierACError, DP_SPECS
from .config import get_secret
from .execution import InMemoryPhaseScheduler, PhaseRunner, PhaseTaskWorker, RecordingScheduler
from .planning import ACCommandPlan, ACPlanner, PlanValidationError, validate_plan
from .telegram import TelegramBotClient, TelegramBotService, TelegramError

logger = logging.getLogger(__name__)


def _parse_kv_pairs(pairs: list[str]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for item in pairs:
        if "=" not in item:
            raise ValueError(f"Expected key=value, got {item!r}")
        key, val = item.split("=", 1)
        out[key.strip()] = val.strip()
    return out


def build_parser() -> argparse.ArgumentParser:
    sub_common = argparse.ArgumentParser(add_help=False)
    sub_common.add_argument(
        "--json",
        action="store_true",
        help="Output JSON.",
    )

    parser = argparse.ArgumentParser(
        description="Stateless CLI for Carrier CMI AC via Tuya Cloud (use `plan` for timed multi-phase sequences)."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("status", parents=[sub_common], help="Read current AC state.")
    sub.add_parser("list-dps", parents=[sub_common], help="List all supported hardware Data Points.")

    p_on = sub.add_parser(
        "on",
        parents=[sub_common],
        help="Send a single-shot Power=True command (does not sleep 16s to blank digit_light; run `set digit_light=false` afterward or use `plan`).",
    )
    p_on.add_argument("--temp", type=int, help="Target temperature (17-30 C).")
    p_on.add_argument("--mode", choices=("auto", "cold", "hot", "wet", "wind"))
    p_on.add_argument("--fan", choices=("1", "2", "3", "4"), help="1=low, 2=med, 3=high, 4=auto")
    p_on.add_argument(
        "--xled",
        dest="xled",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Optional secondary xled toggle (omitted by default to avoid extra beeps).",
    )
    p_on.add_argument(
        "--mute",
        dest="mute",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Set mute / ultra-quiet mode.",
    )

    sub.add_parser(
        "off",
        parents=[sub_common],
        help="Send a single-shot Power=False command (does not sleep to blank standby LED; run `set digit_light=false` afterward or use `plan`).",
    )

    sub.add_parser(
        "step",
        parents=[sub_common],
        help="Send a single louver step pulse (step=True).",
    )

    p_set = sub.add_parser("set", parents=[sub_common], help="Set arbitrary DP key=value pairs.")
    p_set.add_argument("items", nargs="+", help="Pairs like digit_light=false temp_set=24")

    p_plan = sub.add_parser(
        "plan",
        parents=[sub_common],
        help="Convert a plain-English request into a relative-delay AC phase plan via Gemini.",
    )
    p_plan.add_argument("prompt", help="Plain-English instruction, e.g. 'turn off in 30 mins'.")
    p_plan.add_argument(
        "--with-state",
        action="store_true",
        help="Fetch current AC state from Tuya Cloud and include safe fields in the prompt.",
    )
    p_plan.add_argument(
        "--validate",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Validate the generated plan against AC hardware rules (default: true).",
    )
    p_plan.add_argument(
        "--execute",
        action="store_true",
        help="Start the plan via PhaseRunner (executes Phase 1 if delay_s=0 and records the next scheduled phase).",
    )

    p_run = sub.add_parser(
        "run-phase",
        parents=[sub_common],
        help="Execute one phase from a saved plan JSON file via PhaseRunner (for local testing).",
    )
    p_run.add_argument("plan_file", help="Path to plan JSON file (or '-' for stdin).")
    p_run.add_argument("--phase", type=int, required=True, help="1-based phase number to execute.")
    p_run.add_argument("--plan-id", default="local-cli", help="Plan identifier for logs/scheduler.")
    p_run.add_argument("--attempt", type=int, default=1, help="1-based attempt counter (default: 1).")

    p_local_bot = sub.add_parser(
        "local-bot",
        help="Run the Telegram bot locally using getUpdates polling and an in-memory phase scheduler.",
    )
    p_local_bot.add_argument(
        "--poll-timeout",
        type=int,
        default=2,
        help="Long-poll timeout in seconds for Telegram getUpdates (default: 2).",
    )
    p_local_bot.add_argument(
        "--delete-webhook",
        action="store_true",
        help="Explicitly delete any active Telegram webhook before polling.",
    )

    p_set_webhook = sub.add_parser(
        "set-webhook",
        help="Register an HTTPS webhook URL with Telegram using TELEGRAM_WEBHOOK_SECRET.",
    )
    p_set_webhook.add_argument(
        "--url",
        required=True,
        help="Public HTTPS webhook endpoint (e.g. https://<service>.run.app/webhook/telegram).",
    )
    p_set_webhook.add_argument(
        "--drop-pending-updates",
        action="store_true",
        help="Drop pending Telegram updates when registering the webhook.",
    )

    return parser


def poll_and_dispatch_once(
    client: TelegramBotClient,
    bot_service: TelegramBotService,
    phase_worker: PhaseTaskWorker,
    scheduler: InMemoryPhaseScheduler,
    *,
    offset: int | None = None,
    poll_timeout: int = 2,
) -> int | None:
    """Run one Telegram polling cycle and execute any due in-memory scheduled tasks."""
    next_offset = offset
    updates = client.get_updates(offset=offset, timeout=poll_timeout)
    for update in updates:
        update_id = update.get("update_id")
        if isinstance(update_id, int) and not isinstance(update_id, bool):
            candidate = update_id + 1
            next_offset = candidate if next_offset is None else max(next_offset, candidate)
        bot_service.handle_update(update)

    for task in scheduler.pop_due_tasks():
        if task.plan is None:
            logger.error(
                "Skipping due task without self-contained plan payload: task_name=%s plan_id=%s",
                task.task_name,
                task.plan_id,
            )
            continue
        phase_worker.execute(
            {
                "plan_id": task.plan_id,
                "phase_number": task.phase.phase,
                "plan": task.plan,
                "attempt": task.attempt,
            },
            external_retries=False,
        )
    return next_offset


def run_local_bot(*, poll_timeout: int = 2, delete_webhook: bool = False) -> int:
    """Start the local Telegram polling loop backed by InMemoryPhaseScheduler."""
    logging.getLogger("httpx").setLevel(logging.WARNING)
    allowed_raw = get_secret("TELEGRAM_ALLOWED_CHAT_ID")
    if not allowed_raw.strip():
        logger.error("TELEGRAM_ALLOWED_CHAT_ID is required for local-bot.")
        return 1

    try:
        client = TelegramBotClient()
    except TelegramError as exc:
        logger.error("Unable to initialize TelegramBotClient: %s", exc)
        return 1

    if delete_webhook:
        try:
            client.delete_webhook(drop_pending_updates=False)
        except TelegramError as exc:
            logger.error("Failed to delete Telegram webhook: %s", exc)
            return 1

    ac = CarrierAC()
    planner = ACPlanner()
    scheduler = InMemoryPhaseScheduler()
    webhook_secret = get_secret("TELEGRAM_WEBHOOK_SECRET")
    secrets = (client.bot_token, webhook_secret)
    bot_service = TelegramBotService(
        ac=ac,
        planner=planner,
        scheduler=scheduler,
        messenger=client,
        allowed_chat_ids=allowed_raw,
        secrets=secrets,
    )
    phase_worker = PhaseTaskWorker(
        ac=ac,
        scheduler=scheduler,
        messenger=client,
        alert_chat_id=bot_service.primary_chat_id,
        secrets=secrets,
    )

    stop_event = threading.Event()
    offset: int | None = None
    logger.info(
        "Starting local-bot polling loop (poll_timeout=%ds, delete_webhook=%s, allowed_chats=%s).",
        poll_timeout,
        delete_webhook,
        list(bot_service.allowed_chat_ids),
    )
    try:
        while not stop_event.is_set():
            try:
                offset = poll_and_dispatch_once(
                    client,
                    bot_service,
                    phase_worker,
                    scheduler,
                    offset=offset,
                    poll_timeout=poll_timeout,
                )
            except TelegramError as exc:
                logger.error("Telegram polling cycle failed: %s", exc)
                stop_event.wait(2.0)
            except Exception as exc:
                logger.error("Unexpected error in local-bot loop: %s", exc, exc_info=True)
                stop_event.wait(1.0)
    except KeyboardInterrupt:
        logger.info("Stopping local-bot polling loop (KeyboardInterrupt).")
    return 0


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        stream=sys.stderr,
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "local-bot":
        return run_local_bot(
            poll_timeout=args.poll_timeout,
            delete_webhook=args.delete_webhook,
        )

    if args.command == "set-webhook":
        webhook_secret = get_secret("TELEGRAM_WEBHOOK_SECRET")
        try:
            client = TelegramBotClient()
            client.set_webhook(
                args.url,
                secret_token=webhook_secret,
                drop_pending_updates=args.drop_pending_updates,
            )
        except TelegramError as exc:
            logger.error("Failed to register Telegram webhook: %s", exc)
            return 1
        print(f"Registered Telegram webhook: {args.url.strip()}")
        return 0

    if args.command == "list-dps":
        rows = [
            {
                "id": s.dp_id,
                "code": s.code,
                "type": s.dp_type,
                "writable": s.writable,
                "min": s.min_val,
                "max": s.max_val,
                "choices": s.choices,
                "description": s.description,
            }
            for s in DP_SPECS
        ]
        if args.json:
            print(json.dumps(rows, indent=2))
        else:
            for r in rows:
                rw = "RW" if r["writable"] else "RO"
                extra = r["choices"] or (f"{r['min']}..{r['max']}" if r["min"] is not None else "")
                print(f"{r['id']:>3} [{rw}] {r['code']:<20} ({r['type']:<6}) {extra} - {r['description']}")
        return 0

    if args.command == "plan":
        if args.execute and not args.validate:
            parser.error("--execute cannot be combined with --no-validate.")
        ac = CarrierAC() if (args.with_state or args.execute) else None
        state = ac.get_status() if (args.with_state and ac is not None) else None
        plan = ACPlanner().plan(args.prompt, state=state)
        warnings: tuple[str, ...] = ()
        validated = None
        if args.validate:
            try:
                validated = validate_plan(plan, initial_state=state)
            except PlanValidationError as exc:
                logger.error(
                    "Plan validation failed.\nFull LLM response:\n%s\nValidation errors:\n- %s",
                    json.dumps(plan.to_dict(), indent=2),
                    "\n- ".join(exc.errors),
                )
                return 1
            plan = validated.plan
            warnings = validated.warnings

        if args.execute and validated is not None:
            assert ac is not None
            scheduler = RecordingScheduler()
            runner = PhaseRunner(ac, scheduler)
            try:
                start_res = runner.start_plan(validated)
            except CarrierACError as exc:
                logger.error("Plan execution failed: %s", exc)
                return 1

            if args.json:
                payload = start_res.to_dict()
                payload["scheduled"] = [item.to_dict() for item in scheduler.scheduled]
                print(json.dumps(payload, indent=2))
            else:
                print(f"[{start_res.status}] {start_res.summary} (plan_id={start_res.plan_id})")
                if start_res.executed is not None:
                    print(
                        f"  Phase {start_res.executed.phase} [{start_res.executed.status}]: "
                        f"{json.dumps(start_res.executed.params)}"
                    )
                for item in scheduler.scheduled:
                    print(
                        f"  Scheduled Phase {item.phase.phase} [in {item.delay_s}s, attempt {item.attempt}] "
                        f"{json.dumps(item.phase.params)}"
                    )
                for warn in start_res.warnings:
                    print(f"  Warning: {warn}")
            return 0

        if args.json:
            out = plan.to_dict()
            if args.validate:
                out["validated"] = True
                out["warnings"] = list(warnings)
            print(json.dumps(out, indent=2))
        else:
            print(f"[{plan.status}] {plan.summary}")
            for cmd in plan.commands:
                note_suffix = f" ({cmd.note})" if cmd.note else ""
                print(f"  Phase {cmd.phase} [+{cmd.delay_s}s] {json.dumps(cmd.params)}{note_suffix}")
            for warn in warnings:
                print(f"  Warning: {warn}")
        return 0

    if args.command == "run-phase":
        raw_text = sys.stdin.read() if args.plan_file == "-" else Path(args.plan_file).read_text(encoding="utf-8")
        plan = ACCommandPlan.from_dict(json.loads(raw_text))
        ac = CarrierAC()
        scheduler = RecordingScheduler()
        runner = PhaseRunner(ac, scheduler)
        try:
            res = runner.run_phase(args.plan_id, plan, phase_number=args.phase, attempt=args.attempt)
        except CarrierACError as exc:
            logger.error("Phase execution failed: %s", exc)
            return 1

        if args.json:
            payload = res.to_dict()
            payload["scheduled"] = [item.to_dict() for item in scheduler.scheduled]
            print(json.dumps(payload, indent=2))
        else:
            print(f"Phase {res.phase} [{res.status}] (plan_id={res.plan_id}, attempt={res.attempt})")
            for item in scheduler.scheduled:
                print(
                    f"  Scheduled Phase {item.phase.phase} [in {item.delay_s}s, attempt {item.attempt}] "
                    f"{json.dumps(item.phase.params)}"
                )
        return 0

    ac = CarrierAC()

    if args.command == "status":
        state = ac.get_status()
        if args.json:
            print(json.dumps(asdict(state), indent=2))
        else:
            print(
                f"Online={state.online} | Power={state.power} | Temp={state.temp_set}C (Room={state.temp_current}C) | "
                f"Mode={state.mode} | Fan={state.fan_speed} | "
                f"DigitLED={state.digit_light} | XLed={state.xled} | Mute={state.mute} | "
                f"VSwing={state.vertical_swing} | HSwing={state.horizontal_swing} | "
                f"FlexiCool={state.flexicool} | Energy={state.power_consumption_kwh} kWh"
            )
        return 0

    if args.command == "on":
        res = ac.set_state(
            power=True,
            temp_c=args.temp,
            mode=args.mode,
            fan_speed=args.fan,
            xled=args.xled,
            mute=args.mute,
        )
        print(json.dumps(res, indent=2) if args.json else "AC turned ON (single-shot).")
        return 0

    if args.command == "off":
        res = ac.set_state(power=False)
        print(json.dumps(res, indent=2) if args.json else "AC turned OFF (single-shot).")
        return 0

    if args.command == "step":
        res = ac.set_properties({"step": True})
        print(json.dumps(res, indent=2) if args.json else "Stepped louver 1x.")
        return 0

    if args.command == "set":
        props = _parse_kv_pairs(args.items)
        res = ac.set_properties(props)
        print(json.dumps(res, indent=2) if args.json else f"Updated {list(props.keys())}.")
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
