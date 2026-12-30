"""Strict allowlist builder matching SentinelAI Packet/RequestSpan/Log/Security/Metric contract."""

from __future__ import annotations

import json
import re
from typing import Any

MAX_BATCH_EVENTS = 30
MAX_PACKET_BYTES = 16_384

VALID_LOG_LEVELS = {"info", "warning", "error", "critical", "ok"}
VALID_METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"}
_TRACE_RE = re.compile(r"^[0-9a-f]{1,64}$")
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,96}$")
_SAFE_ROUTE_RE = re.compile(r"^/[A-Za-z0-9_/{}:.-]{0,95}$")
_LABEL_RE = re.compile(r"^[a-z0-9_-]{1,64}$")
_SAFE_CODE_RE = re.compile(r"^[a-z0-9_]{1,64}$")

SERVICE_KEY_FILES = {
    "api": "api.key",
    "relay": "relay.key",
    "rules": "rules.key",
    "notifications": "notifications.key",
    "access": "access.key",
    "ready_messages": "ready_messages.key",
    "oldest_work": "oldest_work.key",
    "missing_contact": "missing_contact.key",
    "pending_export": "pending_export.key",
}


class TelemetryValidationError(ValueError):
    pass


def build_safe_event(kind: str, fields: dict[str, Any]) -> dict[str, Any]:
    """Validate and construct an allowlisted event without raw payloads or PII."""
    event_id = str(fields.get("event_id", ""))
    if not _SAFE_ID_RE.fullmatch(event_id):
        raise TelemetryValidationError("invalid_event_id")

    ts = fields.get("timestamp")
    if not isinstance(ts, int) or isinstance(ts, bool) or ts <= 0:
        raise TelemetryValidationError("invalid_timestamp")

    if kind == "request":
        trace_id = str(fields.get("trace_id", ""))
        span_id = str(fields.get("span_id", ""))
        method = str(fields.get("method", "")).upper()
        route = str(fields.get("route", ""))
        status = fields.get("status")
        latency_ms = fields.get("latency_ms")
        if not _TRACE_RE.fullmatch(trace_id):
            raise TelemetryValidationError("invalid_trace_id")
        if not _LABEL_RE.fullmatch(span_id):
            raise TelemetryValidationError("invalid_span_id")
        if method not in VALID_METHODS:
            raise TelemetryValidationError("invalid_method")
        if not _SAFE_ROUTE_RE.fullmatch(route):
            raise TelemetryValidationError("invalid_route")
        if not isinstance(status, int) or not (100 <= status <= 599):
            raise TelemetryValidationError("invalid_status")
        if (
            not isinstance(latency_ms, (int, float))
            or isinstance(latency_ms, bool)
            or not 0 <= latency_ms <= 86_400_000
        ):
            raise TelemetryValidationError("invalid_latency_ms")
        return {
            "kind": "request",
            "event_id": event_id,
            "timestamp": ts,
            "trace_id": trace_id,
            "span_id": span_id,
            "method": method,
            "route": route,
            "status": status,
            "latency_ms": float(latency_ms),
        }

    if kind == "log":
        level = str(fields.get("level", ""))
        if level not in VALID_LOG_LEVELS:
            # 'warn' is explicitly rejected by SentinelAI contract
            raise TelemetryValidationError(f"invalid_level:{level}")
        category = str(fields.get("category", ""))
        code = str(fields.get("code", ""))
        if category not in {
            "timeout",
            "database",
            "access",
            "availability",
            "capacity",
            "exception",
            "connection",
        } or not _SAFE_CODE_RE.fullmatch(code):
            raise TelemetryValidationError("invalid_category_or_code")
        ev: dict[str, Any] = {
            "kind": "log",
            "event_id": event_id,
            "timestamp": ts,
            "level": level,
            "category": category,
            "code": code,
        }
        if "trace_id" in fields and fields["trace_id"] is not None:
            trace_id = str(fields["trace_id"])
            if not _TRACE_RE.fullmatch(trace_id):
                raise TelemetryValidationError("invalid_trace_id")
            ev["trace_id"] = trace_id
        return ev

    if kind == "metric":
        value = fields.get("value")
        if (
            not isinstance(value, (int, float))
            or isinstance(value, bool)
            or not -1e15 <= value <= 1e15
        ):
            raise TelemetryValidationError("invalid_metric_value")
        return {
            "kind": "metric",
            "event_id": event_id,
            "timestamp": ts,
            "value": value,
        }

    if kind == "security":
        event = str(fields.get("event", ""))
        actor = str(fields.get("actor", ""))
        zone = str(fields.get("zone", ""))
        if event not in {
            "auth_failure",
            "auth_success",
            "access_denied",
            "privilege_change",
            "policy_violation",
        } or not _LABEL_RE.fullmatch(zone):
            raise TelemetryValidationError("invalid_security_field")
        if not _LABEL_RE.fullmatch(actor):
            raise TelemetryValidationError("invalid_actor_alias")
        return {
            "kind": "security",
            "event_id": event_id,
            "timestamp": ts,
            "event": event,
            "actor": actor,
            "zone": zone,
        }

    raise TelemetryValidationError(f"unsupported_kind:{kind}")


def encode_packet(events: list[dict[str, Any]]) -> bytes:
    """Validate batch size (<=30 unique IDs) and encoded byte limit (<=16384)."""
    if not (1 <= len(events) <= MAX_BATCH_EVENTS):
        raise TelemetryValidationError("invalid_batch_count")
    ids = [e.get("event_id") for e in events]
    if len(set(ids)) != len(ids):
        raise TelemetryValidationError("duplicate_event_ids_in_batch")
    encoded = json.dumps({"events": events}, separators=(",", ":")).encode("utf-8")
    if len(encoded) > MAX_PACKET_BYTES:
        raise TelemetryValidationError("packet_too_large")
    return encoded


def export_safe(
    service_name: str, kind: str, fields: dict[str, Any]
) -> tuple[dict[str, Any] | None, str | None]:
    """Validate a single event for safe telemetry export; isolate rejections."""
    if service_name not in SERVICE_KEY_FILES:
        return None, f"unknown_service:{service_name}"
    expected = {
        "api": "request",
        "relay": "log",
        "rules": "log",
        "notifications": "log",
        "access": "security",
    }
    if kind != expected.get(service_name, "metric"):
        return None, "service_kind_mismatch"
    try:
        ev = build_safe_event(kind, fields)
        # Ensure single event fits packet contract
        encode_packet([ev])
        return ev, None
    except TelemetryValidationError as exc:
        return None, str(exc)
