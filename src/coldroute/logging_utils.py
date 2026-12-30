"""Structured JSON logging with strict field allowlist."""

from __future__ import annotations

import datetime as dt
import json
import logging
import sys
from typing import Any

SAFE_LOG_KEYS = {
    "service",
    "event",
    "code",
    "trace_id",
    "request_id",
    "message_id",
    "reading_id",
    "trip_id",
    "incident_id",
    "job_id",
    "seq",
    "status",
    "latency_ms",
    "attempt",
    "count",
    "reason",
    "duration_ms",
}


class SafeJsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
            "level": record.levelname.lower(),
            "logger": record.name,
            "msg": record.getMessage(),
        }
        extra_fields = getattr(record, "safe_fields", None)
        if isinstance(extra_fields, dict):
            for key, value in extra_fields.items():
                if key in SAFE_LOG_KEYS:
                    payload[key] = value
        return json.dumps(payload, separators=(",", ":"), default=str)


def configure_logging(level: int = logging.INFO) -> None:
    root = logging.getLogger()
    root.handlers.clear()
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(SafeJsonFormatter())
    root.addHandler(handler)
    root.setLevel(level)


def log_safe(logger: logging.Logger, level: int, msg: str, **fields: Any) -> None:
    filtered = {k: v for k, v in fields.items() if k in SAFE_LOG_KEYS}
    logger.log(level, msg, extra={"safe_fields": filtered})
