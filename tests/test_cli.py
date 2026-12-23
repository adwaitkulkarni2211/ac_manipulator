"""Unit tests for ac_controller.cli commands, execution flows, and local-bot polling."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock, patch

from ac_controller.ac import ACState, CarrierAC
from ac_controller.cli import build_parser, main, poll_and_dispatch_once
from ac_controller.execution import InMemoryPhaseScheduler, PhaseTaskWorker
from ac_controller.planning import ACCommandPlan
from ac_controller.telegram import TelegramBotService


class FakeMessenger:
    def __init__(self) -> None:
        self.sent: list[tuple[int | str, str]] = []

    def send_message(self, chat_id: int | str, text: str) -> dict:
        self.sent.append((chat_id, text))
        return {"ok": True, "result": {"message_id": len(self.sent)}}


class CLITests(unittest.TestCase):
    def _make_ac(self) -> tuple[CarrierAC, MagicMock]:
        mock_cloud = MagicMock()
        mock_cloud.cloudrequest.return_value = {"success": True, "result": {}}
        ac = CarrierAC(
            device_id="dev123",
            region="in",
            access_id="id",
            access_secret="sec",
            cloud_client=mock_cloud,
        )
        return ac, mock_cloud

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

    def test_cli_plan_subcommand_parsing(self) -> None:
        parser = build_parser()
        args = parser.parse_args(["plan", "turn off in 30 mins", "--with-state", "--json"])
        self.assertEqual(args.command, "plan")
        self.assertEqual(args.prompt, "turn off in 30 mins")
        self.assertTrue(args.with_state)
        self.assertTrue(args.json)

    def test_cli_plan_no_validate_flag(self) -> None:
        parser = build_parser()
        args = parser.parse_args(["plan", "turn off", "--no-validate"])
        self.assertFalse(args.validate)

    def test_cli_plan_execute_and_validation_error_logging(self) -> None:
        parser = build_parser()
        args = parser.parse_args(["plan", "turn off in 30 mins", "--execute", "--json"])
        self.assertTrue(args.execute)
        self.assertTrue(args.validate)

        with self.assertRaises(SystemExit) as ctx:
            main(["plan", "turn off", "--no-validate", "--execute"])
        self.assertNotEqual(ctx.exception.code, 0)

        bad_plan = ACCommandPlan.from_dict(
            {
                "status": "ok",
                "summary": "Off in 10m",
                "commands": [{"phase": 1, "delay_s": 0, "params": {"count_off": 10}}],
            }
        )
        with patch("ac_controller.cli.ACPlanner") as mock_planner_cls:
            mock_planner_cls.return_value.plan.return_value = bad_plan
            with self.assertLogs("ac_controller.cli", level="ERROR") as logs:
                code = main(["plan", "turn off in 10 mins", "--json"])
        self.assertEqual(code, 1)
        joined = "\n".join(logs.output)
        self.assertIn('"count_off": 10', joined)
        self.assertIn("minimum 30 min", joined)

    def test_cli_plan_execute_and_run_phase(self) -> None:
        ac, mock_cloud = self._make_ac()
        plan_obj = ACCommandPlan.from_dict(
            {
                "status": "ok",
                "summary": "Turn on at 25C and blank LED",
                "commands": [
                    {"phase": 1, "delay_s": 0, "params": {"Power": True, "temp_set": 25}},
                    {"phase": 2, "delay_s": 16, "params": {"digit_light": False}},
                ],
            }
        )
        stdout_buf = io.StringIO()
        with (
            patch("ac_controller.cli.CarrierAC", return_value=ac),
            patch("ac_controller.cli.ACPlanner") as mock_planner_cls,
            redirect_stdout(stdout_buf),
        ):
            mock_planner_cls.return_value.plan.return_value = plan_obj
            code = main(["plan", "turn on at 25", "--execute", "--json"])
        self.assertEqual(code, 0)
        out = json.loads(stdout_buf.getvalue())
        self.assertEqual(out["status"], "completed")
        self.assertEqual(out["executed"]["phase"], 1)
        self.assertEqual(len(out["scheduled"]), 1)
        self.assertEqual(out["scheduled"][0]["phase"]["phase"], 2)
        self.assertEqual(out["scheduled"][0]["delay_s"], 16)

        with tempfile.TemporaryDirectory() as tmpdir:
            plan_file = Path(tmpdir) / "plan.json"
            plan_file.write_text(json.dumps(plan_obj.to_dict()), encoding="utf-8")
            mock_cloud.cloudrequest.side_effect = [
                {"success": True, "result": {"is_online": True}},
                {"success": True, "result": {"properties": [{"code": "Power", "value": True}, {"code": "count_on", "value": 0}]}},
                {"success": True, "result": {}},
            ]
            run_buf = io.StringIO()
            with patch("ac_controller.cli.CarrierAC", return_value=ac), redirect_stdout(run_buf):
                code2 = main(["run-phase", str(plan_file), "--phase", "2", "--plan-id", "p-test", "--json"])
            self.assertEqual(code2, 0)
            out2 = json.loads(run_buf.getvalue())
            self.assertEqual(out2["phase"], 2)
            self.assertEqual(out2["status"], "completed")
            self.assertEqual(out2["scheduled"], [])

    def test_cli_local_bot_polling_and_dispatch(self) -> None:
        parser = build_parser()
        args = parser.parse_args(["local-bot", "--poll-timeout", "5", "--delete-webhook"])
        self.assertEqual(args.poll_timeout, 5)
        self.assertTrue(args.delete_webhook)

        clock_box = [1000.0]
        ac = MagicMock()
        ac.device_id = "dev-secret-999"
        ac.access_id = "acc-id-999"
        ac.access_secret = "acc-secret-999"
        ac.get_status.return_value = ACState(online=True, power=True, digit_light=False)
        ac.set_properties.return_value = {"success": True, "result": {}}
        planner = MagicMock()
        scheduler = InMemoryPhaseScheduler(clock=lambda: clock_box[0])
        messenger = FakeMessenger()
        service = TelegramBotService(
            ac=ac,
            planner=planner,
            scheduler=scheduler,
            messenger=messenger,
            allowed_chat_ids="1001",
            clock=lambda: clock_box[0],
        )
        worker = PhaseTaskWorker(
            ac=ac,
            scheduler=scheduler,
            messenger=messenger,
            alert_chat_id=1001,
        )

        plan = ACCommandPlan.from_dict(
            {
                "status": "ok",
                "summary": "Turn off now and blank LED after 2s",
                "commands": [
                    {"phase": 1, "delay_s": 0, "params": {"Power": False}},
                    {"phase": 2, "delay_s": 2, "params": {"digit_light": False}},
                ],
            }
        )
        planner.plan.return_value = plan

        tg_client = MagicMock()
        tg_client.get_updates.return_value = [
            {"update_id": 100, "message": {"chat": {"id": 1001}, "text": "turn off now"}}
        ]

        next_offset = poll_and_dispatch_once(
            tg_client,
            service,
            worker,
            scheduler,
            offset=None,
            poll_timeout=2,
        )
        self.assertEqual(next_offset, 101)
        ac.set_properties.assert_called_once_with({"Power": False})
        self.assertEqual([t.task_name for t in scheduler.list_tasks()], ["u100-p2"])
        self.assertEqual(len(messenger.sent), 1)

        tg_client.get_updates.return_value = []
        ac.set_properties.reset_mock()
        clock_box[0] = 1002.0
        next_offset_2 = poll_and_dispatch_once(
            tg_client,
            service,
            worker,
            scheduler,
            offset=next_offset,
            poll_timeout=2,
        )
        self.assertEqual(next_offset_2, 101)
        ac.set_properties.assert_called_once_with({"digit_light": False})
        self.assertEqual(scheduler.list_tasks(), [])
        self.assertEqual(len(messenger.sent), 1)

    def test_cli_set_webhook_command(self) -> None:
        parser = build_parser()
        args = parser.parse_args(
            ["set-webhook", "--url", "https://ac.run.app/webhook/telegram", "--drop-pending-updates"]
        )
        self.assertEqual(args.command, "set-webhook")
        self.assertEqual(args.url, "https://ac.run.app/webhook/telegram")
        self.assertTrue(args.drop_pending_updates)

        mock_client = MagicMock()
        mock_client.set_webhook.return_value = {"ok": True, "result": True}
        stdout_buf = io.StringIO()
        with (
            patch("ac_controller.cli.get_secret", return_value="hook-secret-abc"),
            patch("ac_controller.cli.TelegramBotClient", return_value=mock_client),
            redirect_stdout(stdout_buf),
        ):
            code = main(["set-webhook", "--url", "https://ac.run.app/webhook/telegram"])
        self.assertEqual(code, 0)
        mock_client.set_webhook.assert_called_once_with(
            "https://ac.run.app/webhook/telegram",
            secret_token="hook-secret-abc",
            drop_pending_updates=False,
        )
        self.assertIn("https://ac.run.app/webhook/telegram", stdout_buf.getvalue())
        self.assertNotIn("hook-secret-abc", stdout_buf.getvalue())


if __name__ == "__main__":
    unittest.main()
