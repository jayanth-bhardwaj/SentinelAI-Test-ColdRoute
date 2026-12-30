"""ColdRoute monitoring boundaries. These tests require no live account or secrets."""

from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest
from sqlalchemy.exc import SQLAlchemyError

from coldroute.config import Settings
from coldroute.telemetry import events, sampler, sender
from coldroute.telemetry.allowlist import export_safe

TRACE = "abc123"
LOG = {
    "event_id": "ok",
    "timestamp": 123,
    "level": "info",
    "code": "relay_published",
    "category": "connection",
}


def test_disabled_does_no_db_work(monkeypatch):
    monkeypatch.setattr(events, "get_settings", lambda: Settings(telemetry_enabled=False))
    db = MagicMock()
    assert not events.enqueue(db, "relay", "log", **LOG)
    assert not db.mock_calls


@pytest.fixture
def monitored(monkeypatch):
    monkeypatch.setattr(
        events, "get_settings", lambda: Settings(telemetry_enabled=True, telemetry_queue_limit=5)
    )
    db = MagicMock()
    db.scalar.return_value = 0
    monkeypatch.setattr(events, "session_scope", lambda: nullcontext(db))
    return db


def test_access_and_request_keep_only_safe_fields(monitored):
    events.record_http("/v1/trips/{trip_id}", "POST", 403, 12.5, TRACE)
    request, denial = [c.args[0] for c in monitored.add.call_args_list]
    assert request.service_name == "api"
    assert request.payload["trace_id"] == TRACE
    assert request.payload["route"] == "/v1/trips/{trip_id}"
    assert request.payload["event_id"] == request.event_id
    assert denial.service_name == "access"
    assert denial.payload["event"] == "access_denied"
    assert denial.payload["actor"] == "anonymous"
    assert request.event_id != denial.event_id


def test_full_queue_counts_drop_without_writing_event(monitored):
    monitored.scalar.return_value = 5
    assert not events.enqueue(monitored, "rules", "log", **LOG)
    monitored.add.assert_not_called()
    assert (
        "dropped_events" in monitored.execute.call_args_list[-2].args[0].compile().params.values()
    )


def test_isolate_export_failure_but_propagate_business_failure(monitored):
    monitored.flush.side_effect = [None, SQLAlchemyError(), SQLAlchemyError()]
    monitored.begin_nested.return_value = nullcontext()
    assert not events.enqueue(monitored, "relay", "log", **LOG)
    monitored.rollback.assert_not_called()
    with pytest.raises(SQLAlchemyError):
        events.enqueue(monitored, "relay", "log", **LOG)


def test_receiver_compatible_labels_and_service_types():
    for change in [{"category": "network"}, {"event_id": "a" * 97}, {"code": "one\ntwo"}]:
        assert export_safe("rules", "log", {**LOG, **change})[0] is None
    assert export_safe("api", "log", LOG)[0] is None
    for value in (float("nan"), float("inf"), 1e16, False):
        assert export_safe("ready_messages", "metric", {**LOG, "value": value})[0] is None
    clean, error = export_safe("rules", "log", {**LOG, "body": "private", "device_id": "private"})
    assert not error and clean == {"kind": "log", **LOG}


def test_broker_failure_is_not_an_empty_queue(monkeypatch):
    settings = Settings(amqp_monitor_url="http://broker.invalid")
    for reply, expected in [
        (httpx.Response(403), None),
        (httpx.Response(200, json={}), None),
        (httpx.Response(200, json={"messages_ready": 0}), 0),
    ]:
        monkeypatch.setattr(sampler.httpx, "get", MagicMock(return_value=reply))
        assert sampler._fetch_ready_messages(settings) == expected


def test_http_and_userinfo_refused_before_sending():
    client = MagicMock()
    for url in ["http://invalid.test/api/ingest", "https://user@invalid.test/api/ingest"]:
        result = sender.send_packet(client=client, endpoint=url, api_key="unused", events=[LOG])
        assert result[0] == "hold"
    client.post.assert_not_called()


def test_missing_ca_fails_closed(monkeypatch, tmp_path):
    settings = Settings(
        telemetry_enabled=True,
        telemetry_endpoint="https://receiver.invalid/api/ingest",
        telemetry_ca_file=tmp_path / "no-ca.crt",
    )
    monkeypatch.setattr(sender, "get_settings", lambda: settings)
    monkeypatch.setattr(sender, "configure_logging", lambda: None)
    with pytest.raises(FileNotFoundError):
        sender.run_telemetry_sender_loop()


def test_one_paused_service_cannot_starve_others(monkeypatch, tmp_path):
    import datetime as dt

    settings = Settings(
        telemetry_enabled=True,
        telemetry_endpoint="https://receiver.invalid/api/ingest",
        telemetry_keys_dir=tmp_path,
    )
    (tmp_path / "rules.key").write_text("local-test")
    db = MagicMock()
    db.execute.return_value.scalars.return_value.all.return_value = [
        SimpleNamespace(id=i, service_name=name, attempts=0, payload={"kind": "log", **LOG})
        for i, name in enumerate(["relay", "relay", "rules"])
    ]
    monkeypatch.setattr(sender, "get_session_factory", lambda: lambda: db)
    monkeypatch.setattr(sender, "db_now", lambda _: dt.datetime.now(dt.UTC))
    monkeypatch.setattr(sender, "_release_retry", MagicMock())
    monkeypatch.setattr(sender, "_mark_sent", MagicMock())
    paused = set()
    client = MagicMock()
    client.post.return_value = httpx.Response(200, json={"accepted": 1, "duplicates": 0})
    stats = sender.export_due_once(client=client, settings=settings, paused_services=paused)
    assert paused == {"relay"}
    assert stats["auth_paused"] == 2 and stats["sent"] == 1
    client.post.assert_called_once()
    # Exclude paused rows in the SQL query, before the 20-row limit.
    sender.export_due_once(client=client, settings=settings, paused_services=paused)
    query = db.execute.call_args.args[0]
    assert "NOT IN" in str(query) and ["relay"] in query.compile().params.values()


def test_reading_receipt_trace_and_route_reach_outbox(monitored, monkeypatch):
    import asyncio
    import uuid

    from coldroute.api import app, routes_device

    monkeypatch.setattr(app, "get_settings", lambda: Settings(telemetry_enabled=True))
    instance = app.create_app()
    instance.dependency_overrides[routes_device.get_db] = lambda: MagicMock()
    instance.dependency_overrides[routes_device.require_device] = lambda: object()
    monkeypatch.setattr(
        routes_device,
        "accept_reading",
        lambda *a, **kw: SimpleNamespace(
            receipt_id=uuid.uuid4(), seq=1, status="accepted", http_status=201, trace_id=TRACE
        ),
    )
    trip_id = str(uuid.uuid4())

    async def request():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=instance), base_url="https://testserver"
        ) as cl:
            return await cl.post(
                "/v1/device/readings?debug=private",
                json={
                    "schema": 1,
                    "trip_id": trip_id,
                    "seq": 1,
                    "observed_at": "2026-06-01T09:00:00Z",
                    "temp_mc": 9200,
                },
            )

    res = asyncio.run(request())
    assert res.status_code == 201
    out = monitored.add.call_args.args[0]
    assert out.service_name == "api"
    assert out.payload["trace_id"] == res.json()["trace_id"] == TRACE
    assert out.payload["route"] == "/v1/device/readings"
    assert trip_id not in str(out.payload) and "temp_mc" not in out.payload
