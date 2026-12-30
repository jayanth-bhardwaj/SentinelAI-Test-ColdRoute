"""AMQP connection helpers and message schema validation."""

from __future__ import annotations

import json
import re
import uuid
from typing import Any

import pika

EXCHANGE_MAIN = "coldroute.v1"
ROUTING_KEY_READING = "reading.accepted.v1"
QUEUE_RULES = "rules.v1"

EXCHANGE_RETRY = "coldroute.retry.v1"
RETRY_TIERS = [
    ("retry.5s", "rules.retry.5s"),
    ("retry.30s", "rules.retry.30s"),
    ("retry.120s", "rules.retry.120s"),
]

EXCHANGE_PARKING = "coldroute.parking.v1"
ROUTING_KEY_PARKED = "reading.parked.v1"
QUEUE_PARKING = "rules.parking.v1"

_TRACE_RE = re.compile(r"^[0-9a-f]{32}$")


def open_blocking_connection(amqp_url: str, heartbeat: int = 30) -> pika.BlockingConnection:
    params = pika.URLParameters(amqp_url)
    params.heartbeat = heartbeat
    params.blocked_connection_timeout = 15
    params.socket_timeout = 10
    return pika.BlockingConnection(params)


def validate_work_message(raw_body: bytes) -> tuple[bool, dict[str, Any] | str]:
    try:
        data = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return False, "invalid_json"
    if not isinstance(data, dict):
        return False, "not_an_object"
    allowed_keys = {"v", "type", "message_id", "reading_id", "trace_id"}
    if set(data.keys()) - allowed_keys:
        return False, "unexpected_fields"
    if data.get("v") != 1:
        return False, f"unsupported_version_{data.get('v')}"
    if data.get("type") != "reading.accepted":
        return False, "invalid_type"
    for field in ("message_id", "reading_id"):
        try:
            uuid.UUID(str(data.get(field, "")))
        except ValueError:
            return False, f"invalid_{field}"
    trace = data.get("trace_id", "")
    if not isinstance(trace, str) or not _TRACE_RE.match(trace):
        return False, "invalid_trace_id"
    return True, data
