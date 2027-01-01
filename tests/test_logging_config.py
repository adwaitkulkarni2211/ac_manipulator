"""Unit tests for Cloud Logging-compatible single-line JSON logging configuration."""

from __future__ import annotations

import io
import json
import logging
import os
import unittest
from unittest.mock import patch

from ac_controller.logging_config import CloudJsonFormatter, configure_logging


class LoggingConfigTests(unittest.TestCase):
    def _cleanup_logger(self, name: str) -> None:
        target = logging.getLogger(name)
        target.handlers.clear()
        target.setLevel(logging.NOTSET)
        target.propagate = True

    def test_formatter_emits_single_line_json_with_severity_logger_and_message(self) -> None:
        formatter = CloudJsonFormatter()
        for level_num, expected_severity in (
            (logging.DEBUG, "DEBUG"),
            (logging.INFO, "INFO"),
            (logging.WARNING, "WARNING"),
            (logging.ERROR, "ERROR"),
            (logging.CRITICAL, "CRITICAL"),
        ):
            record = logging.LogRecord(
                name="ac_controller.telegram.service",
                level=level_num,
                pathname=__file__,
                lineno=1,
                msg="Scheduled plan %s phase %d",
                args=("u123", 1),
                exc_info=None,
            )
            rendered = formatter.format(record)
            self.assertNotIn("\n", rendered)
            payload = json.loads(rendered)
            self.assertEqual(
                payload,
                {
                    "severity": expected_severity,
                    "logger": "ac_controller.telegram.service",
                    "message": "Scheduled plan u123 phase 1",
                },
            )
            self.assertNotIn("exception", payload)

    def test_formatter_includes_exception_traceback_as_single_line_json(self) -> None:
        formatter = CloudJsonFormatter()
        try:
            raise ValueError("boom")
        except ValueError:
            record = logging.LogRecord(
                name="ac_controller.execution.worker",
                level=logging.ERROR,
                pathname=__file__,
                lineno=1,
                msg="Phase failed",
                args=(),
                exc_info=True,
            )
            import sys

            record.exc_info = sys.exc_info()

        rendered = formatter.format(record)
        self.assertNotIn("\n", rendered)
        payload = json.loads(rendered)
        self.assertEqual(payload["severity"], "ERROR")
        self.assertEqual(payload["logger"], "ac_controller.execution.worker")
        self.assertEqual(payload["message"], "Phase failed")
        self.assertIn("Traceback", payload["exception"])
        self.assertIn("ValueError: boom", payload["exception"])

    def test_configure_logging_defaults_to_info_and_emits_child_logger_records(self) -> None:
        logger_name = "ac_controller_test_default"
        self.addCleanup(self._cleanup_logger, logger_name)
        buf = io.StringIO()

        with patch.dict(os.environ, {}, clear=True):
            pkg_logger = configure_logging(stream=buf, logger_name=logger_name)

        self.assertEqual(pkg_logger.level, logging.INFO)
        self.assertFalse(pkg_logger.propagate)

        child = logging.getLogger(f"{logger_name}.telegram.service")
        child.debug("hidden debug")
        child.info("accepted request %d", 42)
        child.warning("offline warning")

        lines = [line for line in buf.getvalue().splitlines() if line.strip()]
        self.assertEqual(len(lines), 2)
        first = json.loads(lines[0])
        second = json.loads(lines[1])
        self.assertEqual(
            first,
            {
                "severity": "INFO",
                "logger": f"{logger_name}.telegram.service",
                "message": "accepted request 42",
            },
        )
        self.assertEqual(second["severity"], "WARNING")
        self.assertEqual(second["message"], "offline warning")

    def test_configure_logging_respects_log_level_env_and_falls_back_on_invalid(self) -> None:
        logger_name = "ac_controller_test_env"
        self.addCleanup(self._cleanup_logger, logger_name)
        buf = io.StringIO()

        with patch.dict(os.environ, {"LOG_LEVEL": "DEBUG"}, clear=True):
            pkg_logger = configure_logging(stream=buf, logger_name=logger_name)
        self.assertEqual(pkg_logger.level, logging.DEBUG)

        with patch.dict(os.environ, {"LOG_LEVEL": "warning"}, clear=True):
            pkg_logger = configure_logging(stream=buf, logger_name=logger_name)
        self.assertEqual(pkg_logger.level, logging.WARNING)

        with patch.dict(os.environ, {"LOG_LEVEL": "NOT_A_VALID_LEVEL"}, clear=True):
            pkg_logger = configure_logging(stream=buf, logger_name=logger_name)
        self.assertEqual(pkg_logger.level, logging.INFO)

    def test_configure_logging_is_idempotent_across_repeated_calls(self) -> None:
        logger_name = "ac_controller_test_idempotent"
        self.addCleanup(self._cleanup_logger, logger_name)
        buf = io.StringIO()

        configure_logging(level="INFO", stream=buf, logger_name=logger_name)
        pkg_logger = configure_logging(level="INFO", stream=buf, logger_name=logger_name)

        self.assertEqual(len(pkg_logger.handlers), 1)
        logging.getLogger(f"{logger_name}.server").info("single line only")

        lines = [line for line in buf.getvalue().splitlines() if line.strip()]
        self.assertEqual(len(lines), 1)
        self.assertEqual(json.loads(lines[0])["message"], "single line only")


if __name__ == "__main__":
    unittest.main()
