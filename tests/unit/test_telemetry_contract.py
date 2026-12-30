"""Telemetry contract tests against fixtures/telemetry/* and a local HTTP receiver stub."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import jsonschema

from coldroute.telemetry.allowlist import (
    TelemetryValidationError,
    build_safe_event,
    encode_packet,
    export_safe,
)
from coldroute.telemetry.sender import send_packet

REPO_ROOT = Path(__file__).resolve().parents[2]
TELEM_FIXTURES = REPO_ROOT / "fixtures" / "telemetry"
SCHEMA = json.loads((REPO_ROOT / "contracts" / "telemetry_v1.schema.json").read_text(encoding="utf-8"))


def test_all_telemetry_fixtures_validate_against_contract():
    mapping = {
        "api.json": "api",
        "rules.json": "rules",
        "oldest-work.json": "oldest_work",
        "access.json": "access",
    }
    for fname, svc in mapping.items():
        raw = json.loads((TELEM_FIXTURES / fname).read_text(encoding="utf-8"))
        jsonschema.validate(instance=raw, schema=SCHEMA)
        ev = raw["events"][0]
        clean, err = export_safe(svc, ev["kind"], ev)
        assert err is None
        assert clean == ev


def test_warn_level_is_rejected():
    clean, err = export_safe(
        "rules",
        "log",
        {
            "event_id": "bad-1",
            "timestamp": 1780304441,
            "level": "warn",
            "category": "availability",
            "code": "temp_high_open",
        },
    )
    assert clean is None
    assert err is not None and "invalid_level" in err


def test_batch_limits_and_duplicate_ids_rejected():
    ev = build_safe_event("metric", {"event_id": "m1", "timestamp": 1780304442, "value": 1})
    try:
        encode_packet([ev, ev])
        raise AssertionError("expected duplicate_event_ids_in_batch")
    except TelemetryValidationError as exc:
        assert "duplicate_event_ids" in str(exc)

    too_many = [
        build_safe_event("metric", {"event_id": f"m{i}", "timestamp": 1780304442, "value": i})
        for i in range(31)
    ]
    try:
        encode_packet(too_many)
        raise AssertionError("expected invalid_batch_count")
    except TelemetryValidationError as exc:
        assert "invalid_batch_count" in str(exc)


def test_sender_handles_accepted_dup_401_422_429_timeout_and_redirect():
    ev = build_safe_event("metric", {"event_id": "m-stub-1", "timestamp": 1780304442, "value": 37})
    responses = [
        httpx.Response(200, json={"accepted": 1, "duplicates": 0}),
        httpx.Response(200, json={"accepted": 0, "duplicates": 1}),
        httpx.Response(401, json={"error": "unauthorized"}),
        httpx.Response(422, json={"error": "invalid"}),
        httpx.Response(429, headers={"Retry-After": "12"}),
        httpx.Response(302, headers={"Location": "https://other.invalid/"}),
    ]
    idx = {"i": 0}

    def handler(req: httpx.Request) -> httpx.Response:
        assert req.headers["Authorization"] == "Bearer test-key"
        assert req.headers["Content-Type"] == "application/json"
        assert int(req.headers["Content-Length"]) == len(req.content)
        r = responses[idx["i"]]
        idx["i"] += 1
        return r

    transport = httpx.MockTransport(handler)
    with httpx.Client(transport=transport) as client:
        assert send_packet(client=client, endpoint="https://stub.local/api/ingest", api_key="test-key", events=[ev])[0] == "ok"
        assert send_packet(client=client, endpoint="https://stub.local/api/ingest", api_key="test-key", events=[ev])[0] == "ok"
        assert send_packet(client=client, endpoint="https://stub.local/api/ingest", api_key="test-key", events=[ev])[0] == "auth_paused"
        assert send_packet(client=client, endpoint="https://stub.local/api/ingest", api_key="test-key", events=[ev])[0] == "hold"
        out, ra, _ = send_packet(client=client, endpoint="https://stub.local/api/ingest", api_key="test-key", events=[ev])
        assert out == "retry" and ra == 12.0
        assert send_packet(client=client, endpoint="https://stub.local/api/ingest", api_key="test-key", events=[ev])[0] == "hold"

    def timeout_handler(_req: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timeout")

    with httpx.Client(transport=httpx.MockTransport(timeout_handler)) as client:
        assert send_packet(client=client, endpoint="https://stub.local/api/ingest", api_key="test-key", events=[ev])[0] == "retry"
