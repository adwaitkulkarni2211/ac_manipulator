"""Unit tests for CarrierAC DP schema, Cloud client, and CLI."""

from __future__ import annotations

import json
import unittest
from unittest.mock import MagicMock

from ac_controller import ACState, CarrierAC, CarrierACError, DeviceOfflineError, RetryablePhaseError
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
    def test_cloud_get_status_and_set_state_single_shot(self) -> None:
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
        ]
        ac = CarrierAC(
            device_id="dev123",
            access_id="id",
            access_secret="sec",
            cloud_client=mock_cloud,
        )
        with self.assertLogs("ac_controller.client", level="INFO") as logs:
            state = ac.get_status()
            ac.set_state(power=True, temp_c=25, mode="cold", fan_speed=3)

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

        issue_call = mock_cloud.cloudrequest.call_args_list[2]
        self.assertEqual(issue_call.args[0], "/v2.0/cloud/thing/dev123/shadow/properties/issue")
        self.assertEqual(issue_call.kwargs["action"], "POST")
        self.assertEqual(
            json.loads(issue_call.kwargs["post"]["properties"]),
            {"Power": True, "temp_set": 25, "mode": "cold", "windspeed": "3"},
        )
        self.assertEqual(mock_cloud.cloudrequest.call_count, 3)
        joined_logs = "\n".join(logs.output)
        self.assertIn("Fetched AC status", joined_logs)
        self.assertIn("Issuing Tuya DP payload", joined_logs)

    def test_cloud_offline_40000801_raises_device_offline_error(self) -> None:
        mock_cloud = MagicMock()
        mock_cloud.cloudrequest.return_value = {
            "success": False,
            "code": 40000801,
            "msg": "device offline",
        }
        ac = CarrierAC(
            device_id="dev123",
            access_id="id",
            access_secret="sec",
            cloud_client=mock_cloud,
        )
        with self.assertLogs("ac_controller.client", level="WARNING") as logs:
            with self.assertRaises(DeviceOfflineError) as ctx:
                ac.set_properties({"Power": True})
        self.assertIsInstance(ctx.exception, RetryablePhaseError)
        self.assertEqual(mock_cloud.cloudrequest.call_count, 1)
        self.assertIn("device offline", "\n".join(logs.output).lower())

    def test_cloud_error_single_shot_logs_error_and_raises(self) -> None:
        mock_cloud = MagicMock()
        mock_cloud.cloudrequest.return_value = {"success": False, "code": 50000, "msg": "error"}
        ac = CarrierAC(
            device_id="dev123",
            access_id="id",
            access_secret="sec",
            cloud_client=mock_cloud,
        )
        with self.assertLogs("ac_controller.client", level="ERROR") as logs:
            with self.assertRaises(CarrierACError):
                ac.set_properties({"Power": True})
        self.assertEqual(mock_cloud.cloudrequest.call_count, 1)
        self.assertIn("Tuya Cloud v2.0 command failed", "\n".join(logs.output))

    def test_get_status_logs_warning_when_offline(self) -> None:
        mock_cloud = MagicMock()
        mock_cloud.cloudrequest.side_effect = [
            {"success": True, "result": {"is_online": False}},
            {"success": True, "result": {"properties": [{"code": "Power", "value": False}]}},
        ]
        ac = CarrierAC(
            device_id="dev123",
            access_id="id",
            access_secret="sec",
            cloud_client=mock_cloud,
        )
        with self.assertLogs("ac_controller.client", level="WARNING") as logs:
            state = ac.get_status()
        self.assertFalse(state.online)
        self.assertIn("is_online=False", "\n".join(logs.output))

    def test_cli_parser_defaults(self) -> None:
        parser = build_parser()
        args = parser.parse_args(["on", "--temp", "24", "--mode", "cold"])
        self.assertEqual(args.command, "on")
        self.assertEqual(args.temp, 24)
        self.assertEqual(args.mode, "cold")
        self.assertIsNone(args.xled)
        self.assertIsNone(args.mute)
        self.assertFalse(args.json)

        args2 = parser.parse_args(["status", "--json"])
        self.assertTrue(args2.json)

        args3 = parser.parse_args(["plan", "turn on at 25", "--execute"])
        self.assertTrue(args3.execute)
        self.assertFalse(hasattr(args3, "wait"))


if __name__ == "__main__":
    unittest.main()
