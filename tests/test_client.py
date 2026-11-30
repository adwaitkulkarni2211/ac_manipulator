"""Unit tests for CarrierAC DP schema, Cloud client, and CLI."""

from __future__ import annotations

import json
import unittest
from unittest.mock import MagicMock

from ac_controller import ACState, CarrierAC, CarrierACError
from ac_controller.cli import build_parser
from ac_controller.dps import DP_BY_CODE


class DPSchemaTests(unittest.TestCase):
    def test_strict_validation_and_cli_parsing(self) -> None:
        self.assertTrue(DP_BY_CODE["Power"].coerce("true"))
        self.assertFalse(DP_BY_CODE["digit_light"].coerce("false"))
        self.assertEqual(DP_BY_CODE["temp_set"].coerce("24"), 24)
        self.assertEqual(DP_BY_CODE["windspeed"].coerce("3"), "3")

    def test_validation_rejects_bad_values(self) -> None:
        with self.assertRaises(KeyError):
            _ = DP_BY_CODE["temp"]  # aliases removed; canonical codes only
        with self.assertRaises(ValueError):
            DP_BY_CODE["temp_set"].coerce(16)
        with self.assertRaises(ValueError):
            DP_BY_CODE["temp_set"].coerce(31)
        with self.assertRaises(ValueError):
            DP_BY_CODE["temp_set"].coerce(True)
        with self.assertRaises(ValueError):
            DP_BY_CODE["digit_light"].coerce("yes")
        with self.assertRaises(ValueError):
            DP_BY_CODE["windspeed"].coerce(3)
        with self.assertRaises(ValueError):
            DP_BY_CODE["mode"].coerce("invalid")
        with self.assertRaises(ValueError):
            DP_BY_CODE["environment_temp"].coerce(22)  # read-only


class CarrierACClientTests(unittest.TestCase):
    def test_cloud_get_status_and_issue_command(self) -> None:
        mock_cloud = MagicMock()
        mock_cloud.cloudrequest.side_effect = [
            {"success": True, "result": {"is_online": True}},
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
            {"success": True, "result": {}},
            {"success": True, "result": {}},
        ]
        ac = CarrierAC(
            device_id="dev123",
            access_id="id",
            access_secret="sec",
            cloud_client=mock_cloud,
        )
        state = ac.get_status()
        self.assertIsInstance(state, ACState)
        self.assertTrue(state.online)
        self.assertFalse(state.power)
        self.assertEqual(state.temp_set, 24)
        self.assertEqual(state.power_consumption_kwh, 123.45)

        self.assertEqual(mock_cloud.cloudrequest.call_args_list[0].args[0], "/v2.0/cloud/thing/dev123")
        self.assertEqual(
            mock_cloud.cloudrequest.call_args_list[1].args[0],
            "/v2.0/cloud/thing/dev123/shadow/properties",
        )

        ac.turn_on(temp_c=25, mode="cold", fan_speed=3, digit_light=False, post_on_delay_s=0)
        first_issue = mock_cloud.cloudrequest.call_args_list[2]
        self.assertEqual(first_issue.args[0], "/v2.0/cloud/thing/dev123/shadow/properties/issue")
        self.assertEqual(first_issue.kwargs["action"], "POST")
        self.assertEqual(
            json.loads(first_issue.kwargs["post"]["properties"]),
            {"Power": True, "temp_set": 25, "mode": "cold", "windspeed": "3"},
        )

        second_issue = mock_cloud.cloudrequest.call_args_list[3]
        self.assertEqual(second_issue.args[0], "/v2.0/cloud/thing/dev123/shadow/properties/issue")
        self.assertEqual(second_issue.kwargs["action"], "POST")
        self.assertEqual(json.loads(second_issue.kwargs["post"]["properties"]), {"digit_light": False})

    def test_cloud_turn_off_blanks_standby_led(self) -> None:
        mock_cloud = MagicMock()
        mock_cloud.cloudrequest.return_value = {"success": True, "result": {}}

        ac = CarrierAC(
            device_id="dev123",
            access_id="id",
            access_secret="sec",
            cloud_client=mock_cloud,
        )
        ac.turn_off(keep_leds_off=True, post_off_delay_s=0)

        self.assertEqual(mock_cloud.cloudrequest.call_count, 2)
        first_issue = mock_cloud.cloudrequest.call_args_list[0]
        self.assertEqual(first_issue.args[0], "/v2.0/cloud/thing/dev123/shadow/properties/issue")
        self.assertEqual(first_issue.kwargs["action"], "POST")
        self.assertEqual(json.loads(first_issue.kwargs["post"]["properties"]), {"Power": False})

        second_issue = mock_cloud.cloudrequest.call_args_list[1]
        self.assertEqual(second_issue.args[0], "/v2.0/cloud/thing/dev123/shadow/properties/issue")
        self.assertEqual(second_issue.kwargs["action"], "POST")
        self.assertEqual(json.loads(second_issue.kwargs["post"]["properties"]), {"digit_light": False})

    def test_cloud_error_retries_and_raises(self) -> None:
        mock_cloud = MagicMock()
        mock_cloud.cloudrequest.return_value = {"success": False, "msg": "error"}
        ac = CarrierAC(
            device_id="dev123",
            access_id="id",
            access_secret="sec",
            cloud_client=mock_cloud,
        )
        with self.assertRaises(CarrierACError):
            ac.set_properties({"Power": True}, retries=2, backoff_s=0)
        self.assertEqual(mock_cloud.cloudrequest.call_count, 2)

    def test_cli_parser_defaults(self) -> None:
        parser = build_parser()
        args = parser.parse_args(["on", "--temp", "24", "--louver-steps", "2"])
        self.assertEqual(args.command, "on")
        self.assertEqual(args.temp, 24)
        self.assertEqual(args.louver_steps, 2)
        self.assertFalse(args.digit_light)
        self.assertIsNone(args.xled)
        self.assertEqual(args.delay, 16.0)
        self.assertFalse(args.json)

        args_delay = parser.parse_args(["on", "--delay", "7.5", "--no-led"])
        self.assertEqual(args_delay.delay, 7.5)
        self.assertFalse(args_delay.digit_light)

        args2 = parser.parse_args(["status", "--json"])
        self.assertTrue(args2.json)


if __name__ == "__main__":
    unittest.main()
