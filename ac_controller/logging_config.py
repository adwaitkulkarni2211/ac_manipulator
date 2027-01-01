"""Cloud Logging-compatible single-line JSON logging configuration."""

from __future__ import annotations

import json
import logging
import os
import sys
from typing import TextIO

_VALID_LEVELS: dict[str, int] = {
    "DEBUG": logging.DEBUG,
    "INFO": logging.INFO,
    "WARNING": logging.WARNING,
    "WARN": logging.WARNING,
    "ERROR": logging.ERROR,
    "CRITICAL": logging.CRITICAL,
}

_SEVERITY_BY_LEVEL: dict[int, str] = {
    logging.DEBUG: "DEBUG",
    logging.INFO: "INFO",
    logging.WARNING: "WARNING",
    logging.ERROR: "ERROR",
    logging.CRITICAL: "CRITICAL",
}

_HANDLER_MARKER = "_ac_json_handler"


def _resolve_level(level: str | int | None) -> int:
    """Resolve an explicit level or LOG_LEVEL env var, defaulting safely to INFO."""
    if isinstance(level, int) and not isinstance(level, bool):
        return level
    raw = level if isinstance(level, str) else os.getenv("LOG_LEVEL", "INFO")
    return _VALID_LEVELS.get(raw.strip().upper(), logging.INFO)


class CloudJsonFormatter(logging.Formatter):
    """Formats log records as single-line JSON objects for Google Cloud Logging."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, str] = {
            "severity": _SEVERITY_BY_LEVEL.get(record.levelno, record.levelname),
            "logger": record.name,
            "message": record.getMessage(),
        }
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False)


def configure_logging(
    level: str | int | None = None,
    *,
    stream: TextIO | None = None,
    logger_name: str = "ac_controller",
) -> logging.Logger:
    """Configure single-line JSON logging idempotently on the application package logger."""
    target = logging.getLogger(logger_name)
    target.setLevel(_resolve_level(level))
    target.propagate = False

    existing = next((h for h in target.handlers if getattr(h, _HANDLER_MARKER, False)), None)
    if isinstance(existing, logging.StreamHandler):
        if stream is not None:
            existing.setStream(stream)
        return target

    handler = logging.StreamHandler(stream or sys.stderr)
    handler.setFormatter(CloudJsonFormatter())
    setattr(handler, _HANDLER_MARKER, True)
    target.addHandler(handler)
    return target


__all__ = ["CloudJsonFormatter", "configure_logging"]
