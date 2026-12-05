"""Unit tests for hardware-aware validation of AC command plans."""

from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone

from ac_controller import ACCommandPlan, ACState, PlanValidationError, validate_plan
from ac_controller.cli import build_parser

IST = timezone(timedelta(hours=5, minutes=30))


class PlanValidatorTests(unittest.TestCase):
    def test_valid_live_gemini_multiphase_plan_with_same_ts_warning(self) -> None:
        raw = {
            "status": "ok",
            "summary": "Setting AC to turn off in 30 minutes, turn on at 3:00 AM tomorrow, and turn off after 1 hour (4:00 AM).",
            "commands": [
                {
                    "phase": 1,
                    "action": "set_properties",
                    "immediate": True,
                    "execute_at": "2026-12-05T11:57:33+05:30",
                    "params": {"count_off": 30},
                },
                {
                    "phase": 2,
                    "action": "set_properties",
                    "immediate": False,
                    "execute_at": "2026-12-05T12:28:33+05:30",
                    "params": {"digit_light": False},
                },
                {
                    "phase": 3,
                    "action": "set_properties",
                    "immediate": False,
                    "execute_at": "2026-12-06T02:00:00+05:30",
                    "params": {"count_on": 60},
                },
                {
                    "phase": 4,
                    "action": "set_properties",
                    "immediate": False,
                    "execute_at": "2026-12-06T03:00:20+05:30",
                    "params": {"digit_light": False},
                },
                {
                    "phase": 5,
                    "action": "set_properties",
                    "immediate": False,
                    "execute_at": "2026-12-06T03:00:20+05:30",
                    "params": {"count_off": 60},
                },
                {
                    "phase": 6,
                    "action": "set_properties",
                    "immediate": False,
                    "execute_at": "2026-12-06T04:01:20+05:30",
                    "params": {"digit_light": False},
                },
            ],
        }
        plan = ACCommandPlan.from_dict(raw)
        now = datetime(2026, 12, 5, 11, 57, 33, tzinfo=IST)
        res = validate_plan(plan, now=now)
        self.assertEqual(res.plan, plan)
        self.assertTrue(any("shares exact timestamp" in w for w in res.warnings))

    def test_clarification_needed_must_have_empty_commands(self) -> None:
        ok_plan = ACCommandPlan.from_dict(
            {"status": "clarification_needed", "summary": "3 AM or 3 PM?", "commands": []}
        )
        res = validate_plan(ok_plan)
        self.assertEqual(res.warnings, ())

        bad_plan = ACCommandPlan.from_dict(
            {
                "status": "clarification_needed",
                "summary": "3 AM or 3 PM?",
                "commands": [
                    {
                        "phase": 1,
                        "action": "turn_off",
                        "immediate": True,
                        "execute_at": "2026-12-05T12:00:00+05:30",
                        "params": {},
                    }
                ],
            }
        )
        with self.assertRaises(PlanValidationError):
            validate_plan(bad_plan)

    def test_rejects_count_off_below_30_minutes(self) -> None:
        plan = ACCommandPlan.from_dict(
            {
                "status": "ok",
                "summary": "Off in 15m",
                "commands": [
                    {
                        "phase": 1,
                        "action": "set_properties",
                        "immediate": True,
                        "execute_at": "2026-12-05T12:00:00+05:30",
                        "params": {"count_off": 15},
                    }
                ],
            }
        )
        with self.assertRaises(PlanValidationError) as ctx:
            validate_plan(plan, now=datetime(2026, 12, 5, 12, 0, 0, tzinfo=IST))
        self.assertIn("minimum 30 min", str(ctx.exception))

    def test_rejects_simultaneous_and_overlapping_timers(self) -> None:
        same_cmd = ACCommandPlan.from_dict(
            {
                "status": "ok",
                "summary": "Bad timers",
                "commands": [
                    {
                        "phase": 1,
                        "action": "set_properties",
                        "immediate": True,
                        "execute_at": "2026-12-05T12:00:00+05:30",
                        "params": {"count_off": 30, "count_on": 90},
                    }
                ],
            }
        )
        with self.assertRaises(PlanValidationError):
            validate_plan(same_cmd, now=datetime(2026, 12, 5, 12, 0, 0, tzinfo=IST))

        overlap = ACCommandPlan.from_dict(
            {
                "status": "ok",
                "summary": "Overlap",
                "commands": [
                    {
                        "phase": 1,
                        "action": "set_properties",
                        "immediate": True,
                        "execute_at": "2026-12-05T12:00:00+05:30",
                        "params": {"count_off": 30},
                    },
                    {
                        "phase": 2,
                        "action": "set_properties",
                        "immediate": False,
                        "execute_at": "2026-12-05T12:15:00+05:30",
                        "params": {"count_on": 60},
                    },
                ],
            }
        )
        with self.assertRaises(PlanValidationError) as ctx:
            validate_plan(overlap, now=datetime(2026, 12, 5, 12, 0, 0, tzinfo=IST))
        self.assertIn("while count_off is still active", str(ctx.exception))

    def test_rejects_digit_light_off_inside_16s_cl_window(self) -> None:
        plan = ACCommandPlan.from_dict(
            {
                "status": "ok",
                "summary": "Too fast after wake",
                "commands": [
                    {
                        "phase": 1,
                        "action": "set_properties",
                        "immediate": True,
                        "execute_at": "2026-12-05T12:00:00+05:30",
                        "params": {"count_on": 60},
                    },
                    {
                        "phase": 2,
                        "action": "set_properties",
                        "immediate": False,
                        "execute_at": "2026-12-05T13:00:10+05:30",
                        "params": {"digit_light": False},
                    },
                ],
            }
        )
        with self.assertRaises(PlanValidationError) as ctx:
            validate_plan(
                plan,
                now=datetime(2026, 12, 5, 12, 0, 0, tzinfo=IST),
                initial_state=ACState(power=False, digit_light=False),
            )
        self.assertIn("'CL' startup window", str(ctx.exception))

    def test_enforces_digit_light_off_before_arming_timer(self) -> None:
        plan = ACCommandPlan.from_dict(
            {
                "status": "ok",
                "summary": "Forgot digit_light=false after count_off expiry",
                "commands": [
                    {
                        "phase": 1,
                        "action": "set_properties",
                        "immediate": True,
                        "execute_at": "2026-12-05T12:00:00+05:30",
                        "params": {"count_off": 30},
                    },
                    {
                        "phase": 2,
                        "action": "set_properties",
                        "immediate": False,
                        "execute_at": "2026-12-05T12:31:00+05:30",
                        "params": {"count_on": 60},
                    },
                ],
            }
        )
        with self.assertRaises(PlanValidationError) as ctx:
            validate_plan(plan, now=datetime(2026, 12, 5, 12, 0, 0, tzinfo=IST))
        self.assertIn("digit_light=False before arming a timer", str(ctx.exception))

    def test_enforces_dp_bounds_and_disallows_power_in_set_properties(self) -> None:
        plan = ACCommandPlan.from_dict(
            {
                "status": "ok",
                "summary": "Invalid DPs",
                "commands": [
                    {
                        "phase": 1,
                        "action": "turn_on",
                        "immediate": True,
                        "execute_at": "2026-12-05T12:00:00+05:30",
                        "params": {"temp_set": 16, "louver_steps": 0},
                    },
                    {
                        "phase": 2,
                        "action": "set_properties",
                        "immediate": False,
                        "execute_at": "2026-12-05T12:05:00+05:30",
                        "params": {"Power": False, "environment_temp": 22},
                    },
                ],
            }
        )
        with self.assertRaises(PlanValidationError) as ctx:
            validate_plan(plan, now=datetime(2026, 12, 5, 12, 0, 0, tzinfo=IST))
        msg = str(ctx.exception)
        self.assertIn("minimum is 17", msg)
        self.assertIn("'louver_steps' must be >= 1", msg)
        self.assertIn("'Power' is not allowed in set_properties", msg)
        self.assertIn("read-only", msg)

    def test_rejects_naive_or_past_or_out_of_order_timestamps(self) -> None:
        naive = ACCommandPlan.from_dict(
            {
                "status": "ok",
                "summary": "Naive ts",
                "commands": [
                    {
                        "phase": 1,
                        "action": "turn_off",
                        "immediate": True,
                        "execute_at": "2026-12-05T12:00:00",
                        "params": {},
                    }
                ],
            }
        )
        with self.assertRaises(PlanValidationError):
            validate_plan(naive, now=datetime(2026, 12, 5, 12, 0, 0, tzinfo=IST))

        past = ACCommandPlan.from_dict(
            {
                "status": "ok",
                "summary": "Past ts",
                "commands": [
                    {
                        "phase": 1,
                        "action": "turn_off",
                        "immediate": False,
                        "execute_at": "2026-12-05T11:50:00+05:30",
                        "params": {},
                    }
                ],
            }
        )
        with self.assertRaises(PlanValidationError):
            validate_plan(past, now=datetime(2026, 12, 5, 12, 0, 0, tzinfo=IST))

    def test_warns_on_redundant_digit_light_off(self) -> None:
        plan = ACCommandPlan.from_dict(
            {
                "status": "ok",
                "summary": "Redundant LED off",
                "commands": [
                    {
                        "phase": 1,
                        "action": "set_properties",
                        "immediate": True,
                        "execute_at": "2026-12-05T12:00:00+05:30",
                        "params": {"digit_light": False},
                    }
                ],
            }
        )
        res = validate_plan(
            plan,
            now=datetime(2026, 12, 5, 12, 0, 0, tzinfo=IST),
            initial_state=ACState(power=True, digit_light=False),
        )
        self.assertTrue(any("already False" in w for w in res.warnings))

    def test_cli_plan_no_validate_flag(self) -> None:
        parser = build_parser()
        args = parser.parse_args(["plan", "turn off", "--no-validate"])
        self.assertFalse(args.validate)


if __name__ == "__main__":
    unittest.main()
