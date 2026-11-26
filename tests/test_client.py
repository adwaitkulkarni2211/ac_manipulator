"""Unit tests for CarrierAC DP schema, Cloud/Local clients, and CLI."""

from __future__ import annotations

import json
import unittest
from unittest.mock import MagicMock

from ac_controller import ACState, CarrierAC, CarrierACError
from ac_controller.cli import build_parser, resolve_common_flags
from ac_controller.dps import resolve_dp_code


class DPSchemaTests(unittest.TestCase):
    def test_coercion_and_aliases(self) -> None:
        self.assertEqual(resolve_dp_code("switch").code, "Power")
        self.assertTrue(resolve_dp_code("switch").coerce("true"))
        self.assertFalse(resolve_dp_code("led").coerce("0"))
        self.assertEqual(resolve_dp_code("temp").coerce("24"), 24)
        self.assertEqual(resolve_dp_code("fan").coerce(3), "3")

    def test_validation_rejects_bad_values(self) -> None:
        with self.assertRaises(ValueError):
            resolve_dp_code("temp_set").coerce(10)
        with self.assertRaises(ValueError):
            resolve_dp_code("mode").coerce("invalid")
        with self.assertRaises(ValueError):
            resolve_dp_code("environment_temp").coerce(22)  # read-only


class CarrierACClientTests(unittest.TestCase):
    def test_cloud_get_status_and_issue_command(self) -> None:
        mock_cloud = MagicMock()
        mock_cloud.cloudrequest.side_effect = [
            {"success": True, "result": {"online": True}},
            {
                "success": True,
                "result": {
                    "properties": [
                        {"code": "Power", "value": False},
                        {"code": "temp_set", "value": 24},
                        {"code": "environment_temp", "value": 27},
                        {"code": "mode", "value": "cold"},
                        {"code": "windspeed", "value": "2"},
                        {"code": "digit_light", "value": False},
                        {"code": "xled", "value": False},
                        {"code": "power_consumption", "value": 12345},
                    ]
                },
            },
            {"success": True, "result": True},
        ]
        mock_cloud.sendcommand.return_value = {"success": True, "result": True}
        ac = CarrierAC(
            device_id="dev123",
            access_id="id",
            access_secret="sec",
            transport="cloud",
            cloud_client=mock_cloud,
        )
        state = ac.get_status()
        self.assertIsInstance(state, ACState)
        self.assertTrue(state.online)
        self.assertFalse(state.power)
        self.assertEqual(state.temp_set, 24)
        self.assertEqual(state.power_consumption_kwh, 123.45)

        ac.turn_on(temp_c=25, mode="cold", fan_speed=3, digit_light=False, post_on_delay_s=0)
        mock_cloud.sendcommand.assert_called_once_with(
            "dev123",
            {
                "commands": [
                    {"code": "switch", "value": True},
                    {"code": "temp_set", "value": 25},
                    {"code": "mode", "value": "cold"},
                    {"code": "windspeed", "value": "3"},
                ]
            },
        )
        call_args = mock_cloud.cloudrequest.call_args_list[2]
        self.assertEqual(call_args.args[0], "/v2.0/cloud/thing/dev123/shadow/properties/issue")
        self.assertEqual(call_args.kwargs["action"], "POST")
        sent_props = json.loads(call_args.kwargs["post"]["properties"])
        self.assertEqual(sent_props, {"digit_light": False})

    def test_local_status_and_set(self) -> None:
        mock_local = MagicMock()
        mock_local.status.return_value = {
            "dps": {"1": True, "2": 23, "4": "cold", "5": "1", "109": 26, "113": False}
        }
        mock_local.set_multiple_values.return_value = {"devId": "dev123"}

        ac = CarrierAC(
            device_id="dev123",
            local_ip="192.168.1.180",
            local_key="secret",
            transport="local",
            local_device=mock_local,
        )
        state = ac.get_status()
        self.assertTrue(state.power)
        self.assertEqual(state.temp_set, 23)
        self.assertFalse(state.digit_light)

        ac.turn_off(keep_leds_off=True, post_off_delay_s=0)
        self.assertEqual(mock_local.set_multiple_values.call_count, 2)
        first_call = mock_local.set_multiple_values.call_args_list[0].args[0]
        second_call = mock_local.set_multiple_values.call_args_list[1].args[0]
        self.assertEqual(first_call, {"1": False})
        self.assertEqual(second_call, {"113": False})

    def test_cloud_error_retries_and_raises(self) -> None:
        mock_cloud = MagicMock()
        mock_cloud.sendcommand.return_value = {"success": True, "result": False}
        ac = CarrierAC(
            device_id="dev123",
            access_id="id",
            access_secret="sec",
            transport="cloud",
            cloud_client=mock_cloud,
        )
        with self.assertRaises(CarrierACError):
            ac.set_properties({"Power": True}, retries=2, backoff_s=0)
        self.assertEqual(mock_cloud.sendcommand.call_count, 2)

    def test_cli_parser_defaults(self) -> None:
        parser = build_parser()
        args = parser.parse_args(["on", "--temp", "24", "--louver-steps", "2"])
        self.assertEqual(args.command, "on")
        self.assertEqual(args.temp, 24)
        self.assertEqual(args.louver_steps, 2)
        self.assertFalse(args.digit_light)
        self.assertIsNone(args.xled)
        self.assertEqual(args.delay, 16.0)
        self.assertEqual(resolve_common_flags(args), ("cloud", False))

        args_delay = parser.parse_args(["on", "--delay", "7.5", "--no-led"])
        self.assertEqual(args_delay.delay, 7.5)
        self.assertFalse(args_delay.digit_light)

        args2 = parser.parse_args(["status", "--via", "local", "--json"])
        self.assertEqual(resolve_common_flags(args2), ("local", True))

        args3 = parser.parse_args(["--via", "local", "status"])
        self.assertEqual(resolve_common_flags(args3), ("local", False))


if __name__ == "__main__":
    unittest.main()
