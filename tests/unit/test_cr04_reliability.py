"""Regression tests for Batch CR-04 (Issues 24-29)."""

from __future__ import annotations

import datetime as dt
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
from edge.store import EdgeStore

from coldroute.api.deps import check_idempotent_replay
from coldroute.config import Settings
from coldroute.notifier import worker as notifier_worker
from coldroute.telemetry import sender


def test_cr04_issue_27_api_receipt_expiry_does_not_replay(monkeypatch):
    now = dt.datetime(2026, 6, 3, 12, 0, 0, tzinfo=dt.UTC)
    expired_row = SimpleNamespace(
        request_digest="old",
        expires_at=now - dt.timedelta(minutes=1),
        http_status=200,
        response_body={"old": True},
    )
    db = MagicMock()
    db.execute.return_value.scalar_one_or_none.return_value = expired_row
    monkeypatch.setattr("coldroute.api.deps.db_now", lambda _db: now)

    _digest, replay = check_idempotent_replay(
        db,
        actor_key="user:u1",
        operation="op",
        idempotency_key="k1",
        payload={"a": 1},
    )
    assert replay is None
    db.delete.assert_called_once_with(expired_row)


def test_cr04_issue_27_edge_prune_uploaded_preserves_pending(tmp_path: Path):
    store = EdgeStore(tmp_path / "prune.sqlite3")
    base = dt.datetime(2026, 6, 1, 9, 0, 0, tzinfo=dt.UTC)
    store.record_sample(trip_id="t1", device_ref="DEV-07", observed_at=base, temp_mc=5000)
    store.record_sample(trip_id="t1", device_ref="DEV-07", observed_at=base + dt.timedelta(seconds=10), temp_mc=5100)
    store.mark_uploaded(trip_id="t1", seq=1, receipt_id="r1", trace_id="0" * 32, status="accepted")
    old_ts = (dt.datetime.now(dt.UTC) - dt.timedelta(hours=72)).strftime("%Y-%m-%dT%H:%M:%SZ")
    store.conn.execute("UPDATE samples SET uploaded_at=? WHERE trip_id='t1' AND seq=1", (old_ts,))
    store.conn.execute("UPDATE receipts SET received_at=? WHERE trip_id='t1' AND seq=1", (old_ts,))

    assert store.prune_old_receipts(retention_hours=48) == 1
    assert store.prune_uploaded_samples(retention_hours=48) == 1
    assert store.pending_count("t1") == 1
    store.close()


def test_cr04_issue_28_notifier_cancels_stale_escalation_before_send(monkeypatch):
    inc_id = uuid.uuid4()
    job_id = uuid.uuid4()
    lease_id = uuid.uuid4()
    job_obj = SimpleNamespace(
        id=job_id,
        lease_id=lease_id,
        action="escalation",
        status="pending",
        cancel_reason=None,
        lease_until=None,
    )
    inc_obj = SimpleNamespace(
        id=inc_id,
        closed_at=None,
        acknowledged_at=dt.datetime.now(dt.UTC),
        recovered_at=None,
    )
    db = MagicMock()
    db.execute.return_value.scalar_one_or_none.return_value = job_obj
    db.get.return_value = inc_obj
    monkeypatch.setattr(notifier_worker, "get_session_factory", lambda: lambda: db)
    monkeypatch.setattr(notifier_worker, "db_now", lambda _: dt.datetime.now(dt.UTC))

    ok, reason = notifier_worker._recheck_and_renew_job(job_id, lease_id, "escalation", str(inc_id), 30)
    assert ok is False
    assert reason == "already_acknowledged"
    assert job_obj.status == "cancelled"
    assert job_obj.lease_id is None


def test_cr04_issue_29_key_replacement_resumes_only_replaced_service(tmp_path: Path):
    relay_key = tmp_path / "relay.key"
    rules_key = tmp_path / "rules.key"
    relay_key.write_text("old-relay-key", encoding="utf-8")
    rules_key.write_text("old-rules-key", encoding="utf-8")

    settings = Settings(
        telemetry_enabled=True,
        telemetry_endpoint="https://receiver.invalid/api/ingest",
        telemetry_keys_dir=tmp_path,
        lease_seconds=0,
    )
    paused = {"relay", "rules"}
    fps = {
        "relay": sender._key_fingerprint(tmp_path, "relay"),
        "rules": sender._key_fingerprint(tmp_path, "rules"),
    }

    # Replace ONLY relay.key
    relay_key.write_text("new-rotated-relay-key", encoding="utf-8")
    sender._refresh_paused_services(settings, paused, fps)

    assert "relay" not in paused
    assert "rules" in paused


def test_cr04_issue_28_sender_skips_send_when_lease_renewal_lost(monkeypatch, tmp_path: Path):
    (tmp_path / "relay.key").write_text("k", encoding="utf-8")
    settings = Settings(
        telemetry_enabled=True,
        telemetry_endpoint="https://receiver.invalid/api/ingest",
        telemetry_keys_dir=tmp_path,
        lease_seconds=0,
    )
    row = SimpleNamespace(
        id=uuid.uuid4(),
        service_name="relay",
        attempts=0,
        payload={
            "kind": "log",
            "event_id": "e1",
            "timestamp": 123,
            "level": "info",
            "code": "relay_published",
            "category": "connection",
        },
    )
    db = MagicMock()
    db.execute.return_value.scalars.return_value.all.return_value = [row]
    monkeypatch.setattr(sender, "get_session_factory", lambda: lambda: db)
    monkeypatch.setattr(sender, "db_now", lambda _: dt.datetime.now(dt.UTC))
    monkeypatch.setattr(sender, "_renew_lease", lambda *_: False)
    client = MagicMock()
    client.post.return_value = httpx.Response(200, json={"accepted": 1, "duplicates": 0})
    stats = sender.export_due_once(client=client, settings=settings, paused_services=set())
    client.post.assert_not_called()
    assert stats["sent"] == 0
