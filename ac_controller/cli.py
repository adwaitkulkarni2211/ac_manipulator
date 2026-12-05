"""Command-line interface for controlling the Carrier Wi-Fi AC."""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict
from typing import Any

from .client import CarrierAC
from .dps import DP_SPECS
from .planner import ACPlanner
from .validator import validate_plan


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

    parser = argparse.ArgumentParser(description="Control Carrier CMI AC via Tuya Cloud.")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("status", parents=[sub_common], help="Read current AC state.")
    sub.add_parser("list-dps", parents=[sub_common], help="List all supported hardware Data Points.")

    p_on = sub.add_parser("on", parents=[sub_common], help="Turn the AC ON.")
    p_on.add_argument("--temp", type=int, help="Target temperature (17-30 C).")
    p_on.add_argument("--mode", choices=("auto", "cold", "hot", "wet", "wind"))
    p_on.add_argument("--fan", choices=("1", "2", "3", "4"), help="1=low, 2=med, 3=high, 4=auto")
    p_on.add_argument("--louver-steps", type=int, default=0, help="Pulse louver step N times.")
    p_on.add_argument(
        "--led",
        dest="digit_light",
        action=argparse.BooleanOptionalAction,
        default=False,
        help="Turn main digit LED on/off (default: off).",
    )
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
    p_on.add_argument(
        "--delay",
        type=float,
        default=16.0,
        help="Post-on delay in seconds before sending display/LED command (default: 16.0).",
    )

    p_off = sub.add_parser("off", parents=[sub_common], help="Turn the AC OFF.")
    p_off.add_argument(
        "--keep-leds-off",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Send post-off digit_light=False in standby to keep Wi-Fi LED off (default: true).",
    )
    p_off.add_argument("--delay", type=float, default=2.0, help="Post-off delay in seconds.")

    p_step = sub.add_parser("step", parents=[sub_common], help="Pulse the louver step control.")
    p_step.add_argument("--count", type=int, default=1, help="Number of louver steps.")

    p_set = sub.add_parser("set", parents=[sub_common], help="Set arbitrary DP key=value pairs.")
    p_set.add_argument("items", nargs="+", help="Pairs like digit_light=false temp_set=24")

    p_plan = sub.add_parser(
        "plan",
        parents=[sub_common],
        help="Convert a plain-English request into a structured AC command plan via Gemini.",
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

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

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
        state = CarrierAC().get_status() if args.with_state else None
        plan = ACPlanner().plan(args.prompt, state=state)
        warnings: tuple[str, ...] = ()
        if args.validate:
            validated = validate_plan(plan, initial_state=state)
            plan = validated.plan
            warnings = validated.warnings
        if args.json:
            out = plan.to_dict()
            if args.validate:
                out["validated"] = True
                out["warnings"] = list(warnings)
            print(json.dumps(out, indent=2))
        else:
            print(f"[{plan.status}] {plan.summary}")
            for cmd in plan.commands:
                timing = "now" if cmd.immediate else cmd.execute_at
                note_suffix = f" ({cmd.note})" if cmd.note else ""
                print(f"  Phase {cmd.phase} [{timing}] {cmd.action} {json.dumps(cmd.params)}{note_suffix}")
            for warn in warnings:
                print(f"  Warning: {warn}")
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
        res = ac.turn_on(
            temp_c=args.temp,
            mode=args.mode,
            fan_speed=args.fan,
            digit_light=args.digit_light,
            xled=args.xled,
            mute=args.mute,
            louver_steps=args.louver_steps,
            post_on_delay_s=args.delay,
        )
        print(json.dumps(res, indent=2) if args.json else "AC turned ON.")
        return 0

    if args.command == "off":
        res = ac.turn_off(keep_leds_off=args.keep_leds_off, post_off_delay_s=args.delay)
        print(json.dumps(res, indent=2) if args.json else "AC turned OFF.")
        return 0

    if args.command == "step":
        ac.step_louver(steps=args.count)
        print(json.dumps({"steps": args.count}) if args.json else f"Stepped louver {args.count}x.")
        return 0

    if args.command == "set":
        props = _parse_kv_pairs(args.items)
        res = ac.set_properties(props)
        print(json.dumps(res, indent=2) if args.json else f"Updated {list(props.keys())}.")
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
