"""Regression tests for Batch CR-01 (Issues 01–08)."""

from __future__ import annotations

import datetime as dt
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest
from edge.recorder import (
    AssignmentPollResult,
    _retry_delay,
    _sampler_thread_main,
    apply_assignment_poll,
    fetch_assignment,
    upload_one_sample,
)
from edge.store import EdgeStore

from coldroute.api.routes_trips import _contact_status
from coldroute.config import Settings
from coldroute.storage.services import missing_ranges_for_trip, trip_effective_contact_time


def test_cr01_issue_01_network_failure_preserves_assignment_and_survives_restart(tmp_path: Path):
    db_file = tmp_path / "edge.sqlite3"
    store = EdgeStore(db_file)
    apply_assignment_poll(
        store,
        AssignmentPollResult(
            status="assigned",
            assignment={"trip_id": "trip-A", "state": "active", "interval_seconds": 10},
        ),
        default_interval=10,
    )
    # Simulated timeout / 503 must return unavailable and NOT clear active assignment
    def fail_handler(_req: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timeout")

    with httpx.Client(transport=httpx.MockTransport(fail_handler)) as client:
        poll = fetch_assignment(client, "https://stub.invalid", "tok")
        assert poll.status == "unavailable"
        apply_assignment_poll(store, poll, default_interval=10)

    saved = store.load_active_assignment()
    assert saved is not None and saved.trip_id == "trip-A" and saved.state == "active"

    # Record 6 ticks, restart store, record 6 more ticks
    base = dt.datetime(2026, 6, 1, 9, 0, 0, tzinfo=dt.UTC)
    for i in range(6):
        seq, st = store.record_sample(
            trip_id=saved.trip_id, device_ref="DEV-07", observed_at=base + dt.timedelta(seconds=i * 10), temp_mc=5000 + i
        )
        assert seq == i + 1 and st == "recorded"
    store.close()

    restarted = EdgeStore(db_file)
    saved2 = restarted.load_active_assignment()
    assert saved2 is not None and saved2.trip_id == "trip-A"
    for i in range(6, 12):
        seq, st = restarted.record_sample(
            trip_id=saved2.trip_id, device_ref="DEV-07", observed_at=base + dt.timedelta(seconds=i * 10), temp_mc=5000 + i
        )
        assert seq == i + 1 and st == "recorded"
    assert restarted.pending_count("trip-A") == 12
    restarted.close()


def test_cr01_issue_02_assignment_switch_stops_old_trip_keeps_pending(tmp_path: Path):
    store = EdgeStore(tmp_path / "edge.sqlite3")
    base = dt.datetime(2026, 6, 1, 9, 0, 0, tzinfo=dt.UTC)
    apply_assignment_poll(
        store,
        AssignmentPollResult(status="assigned", assignment={"trip_id": "trip-A", "state": "active", "interval_seconds": 10}),
        10,
    )
    seq_a, _ = store.record_sample(trip_id="trip-A", device_ref="DEV-07", observed_at=base, temp_mc=5000)
    assert seq_a == 1

    # Confirmed switch from A to B
    apply_assignment_poll(
        store,
        AssignmentPollResult(status="assigned", assignment={"trip_id": "trip-B", "state": "active", "interval_seconds": 10}),
        10,
    )
    assert store.load_active_assignment().trip_id == "trip-B"  # type: ignore[union-attr]
    # Writes to A are now blocked (sealed), while A's pending row remains queued for upload!
    assert store.record_sample(trip_id="trip-A", device_ref="DEV-07", observed_at=base, temp_mc=5100) == (None, "sealed")
    assert store.pending_count("trip-A") == 1
    assert "trip-A" in store.pending_trips()
    # New writes go to B starting at seq 1
    seq_b, _ = store.record_sample(trip_id="trip-B", device_ref="DEV-07", observed_at=base, temp_mc=5200)
    assert seq_b == 1
    store.close()


def test_cr01_issue_03_seal_blocks_further_writes_and_persists_finishing(tmp_path: Path):
    db_file = tmp_path / "edge.sqlite3"
    store = EdgeStore(db_file)
    base = dt.datetime(2026, 6, 1, 9, 0, 0, tzinfo=dt.UTC)
    apply_assignment_poll(
        store,
        AssignmentPollResult(status="assigned", assignment={"trip_id": "trip-1", "state": "active", "interval_seconds": 10}),
        10,
    )
    assert store.record_sample(trip_id="trip-1", device_ref="DEV-07", observed_at=base, temp_mc=5000) == (1, "recorded")
    assert store.seal_final_seq("trip-1", 1) == 1
    assert store.seal_final_seq("trip-1", 1) == 1  # idempotent
    with pytest.raises(ValueError):
        store.seal_final_seq("trip-1", 2)  # cannot re-seal to different value
    assert store.record_sample(trip_id="trip-1", device_ref="DEV-07", observed_at=base, temp_mc=5100) == (None, "sealed")

    # Switching to finishing preserves pending row across restart
    apply_assignment_poll(
        store,
        AssignmentPollResult(status="assigned", assignment={"trip_id": "trip-1", "state": "finishing", "interval_seconds": 10, "final_seq": 1}),
        10,
    )
    store.close()

    reopened = EdgeStore(db_file)
    saved = reopened.load_active_assignment()
    assert saved is not None and saved.state == "finishing" and saved.final_seq == 1
    assert reopened.pending_count("trip-1") == 1
    assert reopened.record_sample(trip_id="trip-1", device_ref="DEV-07", observed_at=base, temp_mc=5100) == (None, "sealed")
    reopened.close()


def test_cr01_issue_04_reused_device_bounded_by_started_at():
    now = dt.datetime(2026, 6, 1, 10, 0, 0, tzinfo=dt.UTC)
    old_contact = now - dt.timedelta(minutes=30)
    settings = Settings(contact_loss_seconds=60, stale_sample_seconds=30)
    dev = SimpleNamespace(last_contact_at=old_contact)

    # 0s after dispatch -> NOT offline!
    trip_0 = SimpleNamespace(state="active", started_at=now, last_observed_at=None)
    assert trip_effective_contact_time(trip_0, dev) == now
    status_0, age_0, _ = _contact_status(trip_0, dev, now, settings)
    assert status_0 != "offline" and age_0 == 0

    # 59s after dispatch -> NOT offline!
    trip_59 = SimpleNamespace(state="active", started_at=now - dt.timedelta(seconds=59), last_observed_at=None)
    status_59, age_59, _ = _contact_status(trip_59, dev, now, settings)
    assert status_59 != "offline" and age_59 == 59

    # 60s after dispatch -> offline!
    trip_60 = SimpleNamespace(state="active", started_at=now - dt.timedelta(seconds=60), last_observed_at=None)
    status_60, age_60, _ = _contact_status(trip_60, dev, now, settings)
    assert status_60 == "offline" and age_60 == 60


def test_cr01_issue_05_missing_ranges_includes_final_seq_tail():
    db = MagicMock()
    # Received 1, 2, 3 with final_seq 5 -> missing 4..5
    db.execute.return_value.scalars.return_value.all.return_value = [1, 2, 3]
    assert missing_ranges_for_trip(db, MagicMock(), final_seq=5) == [{"from_seq": 4, "to_seq": 5}]
    # Zero received samples with final_seq 5 -> missing 1..5
    db.execute.return_value.scalars.return_value.all.return_value = []
    assert missing_ranges_for_trip(db, MagicMock(), final_seq=5) == [{"from_seq": 1, "to_seq": 5}]
    # Complete 1..5 -> empty
    db.execute.return_value.scalars.return_value.all.return_value = [1, 2, 3, 4, 5]
    assert missing_ranges_for_trip(db, MagicMock(), final_seq=5) == []


def test_cr01_issue_07_sampler_thread_monotonic_cadence(tmp_path: Path):
    db_file = tmp_path / "cadence.sqlite3"
    store = EdgeStore(db_file)
    store.save_active_assignment(trip_id="trip-c", state="active", interval_seconds=1, final_seq=None)
    stop = threading.Event()
    sensor = SimpleNamespace(read_temp_mc=lambda: 5000)
    t = threading.Thread(
        target=_sampler_thread_main,
        kwargs={
            "db_path": str(db_file),
            "device_ref": "DEV-07",
            "sensor": sensor,
            "default_interval": 1,
            "stop_event": stop,
        },
        daemon=True,
    )
    t.start()
    time.sleep(2.4)
    stop.set()
    t.join(timeout=3.0)
    # Expect at least 2 samples recorded strictly independent of any uploader
    assert store.pending_count("trip-c") >= 2
    store.close()


def test_cr01_issue_08_strict_receipts_hol_order_and_retry_after_120(tmp_path: Path):
    store = EdgeStore(tmp_path / "hol.sqlite3")
    base = dt.datetime(2026, 6, 1, 9, 0, 0, tzinfo=dt.UTC)
    store.record_sample(trip_id="t1", device_ref="DEV-07", observed_at=base, temp_mc=5000)
    store.record_sample(trip_id="t1", device_ref="DEV-07", observed_at=base + dt.timedelta(seconds=10), temp_mc=5100)

    p1 = store.oldest_pending("t1", now=base)
    assert p1 is not None and p1.seq == 1

    # Missing/unexpected status on HTTP 200 must NOT mark uploaded
    def bad_receipt(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"receipt_id": "r1", "seq": 1, "trace_id": "0" * 32, "status": "weird"})

    with httpx.Client(transport=httpx.MockTransport(bad_receipt)) as client:
        out = upload_one_sample(client=client, store=store, sample=p1, api_url="https://stub.invalid", device_token="tok")
    assert out == "retry_invalid_receipt"
    assert store.pending_count("t1") == 2

    # Head-of-line order: while seq 1 is deferred, seq 2 must NOT overtake it!
    assert store.oldest_pending("t1", now=base) is None

    # Retry-After: 120 must be respected (not capped at 60s)
    assert _retry_delay(0, "120") == 120.0
    assert _retry_delay(10, None) <= 60.0
    store.close()
