"""Unit tests for hardware-aware validation of AC command plans."""

from __future__ import annotations

import unittest

from ac_controller import ACCommandPlan, ACState, PlanValidationError, validate_plan
from ac_controller.cli import build_parser


class PlanValidatorTests(unittest.TestCase):
    def test_valid_multiphase_relative_delay_plan(self) -> None:
        raw = {
            "status": "ok",
            "summary": "Off in 30m, wake in 2h for 1h.",
            "commands": [
                {"phase": 1, "delay_s": 0, "params": {"count_off": 30}},
                {"phase": 2, "delay_s": 1875, "params": {"digit_light": False}},
                {"phase": 3, "delay_s": 2, "params": {"count_on": 60}},
                {"phase": 4, "delay_s": 3680, "params": {"digit_light": False, "temp_set": 24}},
                {"phase": 5, "delay_s": 2, "params": {"count_off": 60}},
                {"phase": 6, "delay_s": 3675, "params": {"digit_light": False}},
            ],
        }
        plan = ACCommandPlan.from_dict(raw)
        with self.assertLogs("ac_controller.validator", level="INFO") as logs:
            res = validate_plan(plan, initial_state=ACState(power=True, digit_light=False))
        self.assertEqual(res.plan, plan)
        self.assertEqual(res.warnings, ())
        self.assertIn("Validated AC plan", "\n".join(logs.output))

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
                "commands": [{"phase": 1, "delay_s": 0, "params": {"Power": False}}],
            }
        )
        with self.assertRaises(PlanValidationError):
            validate_plan(bad_plan)

    def test_rejects_negative_delay_and_empty_params(self) -> None:
        neg_delay = ACCommandPlan.from_dict(
            {
                "status": "ok",
                "summary": "Negative delay",
                "commands": [{"phase": 1, "delay_s": -5, "params": {"Power": False}}],
            }
        )
        with self.assertRaises(PlanValidationError):
            validate_plan(neg_delay)

        empty_params = ACCommandPlan.from_dict(
            {
                "status": "ok",
                "summary": "Empty params",
                "commands": [{"phase": 1, "delay_s": 0, "params": {}}],
            }
        )
        with self.assertRaises(PlanValidationError):
            validate_plan(empty_params)

    def test_rejects_standby_operating_dps_when_power_is_false(self) -> None:
        # Power=False in initial state + temp_set without Power=True
        standby_temp = ACCommandPlan.from_dict(
            {
                "status": "ok",
                "summary": "Temp while off",
                "commands": [{"phase": 1, "delay_s": 0, "params": {"temp_set": 24}}],
            }
        )
        with self.assertRaises(PlanValidationError) as ctx:
            validate_plan(standby_temp, initial_state=ACState(power=False))
        self.assertIn("ignored in standby", str(ctx.exception))

        # temp_set paired with count_on (even without initial_state)
        count_on_with_temp = ACCommandPlan.from_dict(
            {
                "status": "ok",
                "summary": "Wake and set temp in same phase",
                "commands": [{"phase": 1, "delay_s": 0, "params": {"count_on": 60, "temp_set": 24}}],
            }
        )
        with self.assertRaises(PlanValidationError) as ctx2:
            validate_plan(count_on_with_temp, initial_state=ACState(power=False, digit_light=False))
        self.assertIn("ignored in standby", str(ctx2.exception))

        # Allowed when paired with Power=True in the same phase
        power_on_with_temp = ACCommandPlan.from_dict(
            {
                "status": "ok",
                "summary": "On at 24C",
                "commands": [
                    {"phase": 1, "delay_s": 0, "params": {"Power": True, "temp_set": 24, "mode": "cold"}},
                    {"phase": 2, "delay_s": 16, "params": {"digit_light": False}},
                ],
            }
        )
        res = validate_plan(power_on_with_temp, initial_state=ACState(power=False))
        self.assertEqual(res.plan, power_on_with_temp)

    def test_rejects_count_off_below_30_minutes(self) -> None:
        plan = ACCommandPlan.from_dict(
            {
                "status": "ok",
                "summary": "Off in 15m",
                "commands": [{"phase": 1, "delay_s": 0, "params": {"count_off": 15}}],
            }
        )
        with self.assertRaises(PlanValidationError) as ctx:
            validate_plan(plan)
        self.assertIn("minimum 30 min", str(ctx.exception))

    def test_rejects_simultaneous_and_overlapping_timers(self) -> None:
        same_cmd = ACCommandPlan.from_dict(
            {
                "status": "ok",
                "summary": "Bad timers",
                "commands": [{"phase": 1, "delay_s": 0, "params": {"count_off": 30, "count_on": 90}}],
            }
        )
        with self.assertRaises(PlanValidationError):
            validate_plan(same_cmd)

        overlap = ACCommandPlan.from_dict(
            {
                "status": "ok",
                "summary": "Overlap",
                "commands": [
                    {"phase": 1, "delay_s": 0, "params": {"count_off": 30}},
                    {"phase": 2, "delay_s": 900, "params": {"count_on": 60}},
                ],
            }
        )
        with self.assertRaises(PlanValidationError) as ctx:
            validate_plan(overlap)
        self.assertIn("while count_off is still active", str(ctx.exception))

    def test_rejects_digit_light_off_inside_post_wake_and_power_on_windows(self) -> None:
        # After count_on: must be >= count_on * 60 + 80
        too_soon_after_wake = ACCommandPlan.from_dict(
            {
                "status": "ok",
                "summary": "Too fast after count_on",
                "commands": [
                    {"phase": 1, "delay_s": 0, "params": {"count_on": 60}},
                    {"phase": 2, "delay_s": 3679, "params": {"digit_light": False}},
                ],
            }
        )
        with self.assertRaises(PlanValidationError) as ctx:
            validate_plan(too_soon_after_wake, initial_state=ACState(power=False, digit_light=False))
        self.assertIn("80s post-wake", str(ctx.exception))

        # After Power=True: must be >= 16s
        too_soon_after_on = ACCommandPlan.from_dict(
            {
                "status": "ok",
                "summary": "Too fast after Power=True",
                "commands": [
                    {"phase": 1, "delay_s": 0, "params": {"Power": True, "temp_set": 25}},
                    {"phase": 2, "delay_s": 10, "params": {"digit_light": False}},
                ],
            }
        )
        with self.assertRaises(PlanValidationError) as ctx2:
            validate_plan(too_soon_after_on, initial_state=ACState(power=False))
        self.assertIn("16s post-wake", str(ctx2.exception))

    def test_enforces_digit_light_off_before_arming_timer(self) -> None:
        plan = ACCommandPlan.from_dict(
            {
                "status": "ok",
                "summary": "Forgot digit_light=false after count_off expiry",
                "commands": [
                    {"phase": 1, "delay_s": 0, "params": {"count_off": 30}},
                    {"phase": 2, "delay_s": 1875, "params": {"count_on": 60}},
                ],
            }
        )
        with self.assertRaises(PlanValidationError) as ctx:
            validate_plan(plan)
        self.assertIn("digit_light=False before arming a timer", str(ctx.exception))

    def test_enforces_dp_bounds_and_read_only_dps(self) -> None:
        plan = ACCommandPlan.from_dict(
            {
                "status": "ok",
                "summary": "Invalid DPs",
                "commands": [
                    {"phase": 1, "delay_s": 0, "params": {"Power": True, "temp_set": 16}},
                    {"phase": 2, "delay_s": 16, "params": {"environment_temp": 22}},
                ],
            }
        )
        with self.assertLogs("ac_controller.validator", level="ERROR"):
            with self.assertRaises(PlanValidationError) as ctx:
                validate_plan(plan)
        msg = str(ctx.exception)
        self.assertIn("minimum is 17", msg)
        self.assertIn("read-only", msg)

    def test_warns_on_redundant_digit_light_off(self) -> None:
        plan = ACCommandPlan.from_dict(
            {
                "status": "ok",
                "summary": "Redundant LED off",
                "commands": [{"phase": 1, "delay_s": 0, "params": {"digit_light": False}}],
            }
        )
        with self.assertLogs("ac_controller.validator", level="WARNING") as logs:
            res = validate_plan(plan, initial_state=ACState(power=True, digit_light=False))
        self.assertTrue(any("already False" in w for w in res.warnings))
        self.assertIn("already False", "\n".join(logs.output))

    def test_cli_plan_no_validate_flag(self) -> None:
        parser = build_parser()
        args = parser.parse_args(["plan", "turn off", "--no-validate"])
        self.assertFalse(args.validate)


if __name__ == "__main__":
    unittest.main()
