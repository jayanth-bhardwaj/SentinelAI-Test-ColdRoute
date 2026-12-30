"""SQLite edge buffer durability, restart persistence, capacity, and receipt tests."""

from __future__ import annotations

import datetime as dt
from pathlib import Path

from edge.store import EdgeStore


def test_sqlite_persists_across_restart_and_preserves_order(tmp_path: Path):
    db_file = tmp_path / "edge.sqlite3"
    trip_id = "72843a82-b3cb-4c48-8ac3-f7171d289e46"
    base = dt.datetime(2026, 6, 1, 9, 0, 0, tzinfo=dt.UTC)

    store = EdgeStore(db_file)
    for i in range(6):
        seq, status = store.record_sample(
            trip_id=trip_id,
            device_ref="DEV-07",
            observed_at=base + dt.timedelta(seconds=i * 10),
            temp_mc=5000 + i * 100,
        )
        assert seq == i + 1
        assert status == "recorded"
    store.close()

    # Simulate process restart while disconnected
    store2 = EdgeStore(db_file)
    for i in range(6, 12):
        seq, status = store2.record_sample(
            trip_id=trip_id,
            device_ref="DEV-07",
            observed_at=base + dt.timedelta(seconds=i * 10),
            temp_mc=5000 + i * 100,
        )
        assert seq == i + 1
        assert status == "recorded"

    assert store2.pending_count(trip_id) == 12
    oldest = store2.oldest_pending(trip_id)
    assert oldest is not None and oldest.seq == 1
    assert oldest.idempotency_key == f"{trip_id}-1"
    store2.mark_uploaded(
        trip_id=trip_id,
        seq=1,
        receipt_id="rcpt-1",
        trace_id="0" * 32,
        status="accepted",
    )
    assert store2.pending_count(trip_id) == 11
    oldest2 = store2.oldest_pending(trip_id)
    assert oldest2 is not None and oldest2.seq == 2
    store2.close()


def test_capacity_warning_and_halt_never_overwrites(tmp_path: Path):
    db_file = tmp_path / "cap.sqlite3"
    store = EdgeStore(db_file, max_pending_slots=10)
    base = dt.datetime(2026, 6, 1, 9, 0, 0, tzinfo=dt.UTC)
    statuses = []
    for i in range(12):
        seq, status = store.record_sample(
            trip_id="t1",
            device_ref="DEV-07",
            observed_at=base + dt.timedelta(seconds=i * 10),
            temp_mc=5000,
        )
        statuses.append((seq, status))
    assert statuses[7][1] == "warning_capacity"  # 8/10 = 80%
    assert statuses[9][0] == 10
    assert statuses[10] == (None, "buffer_full")
    assert statuses[11] == (None, "buffer_full")
    stats = store.get_stats("t1")
    assert stats["pending"] == 10
    assert stats["missed_intervals"] == 2
    store.close()


def test_quarantine_and_seal(tmp_path: Path):
    store = EdgeStore(tmp_path / "q.sqlite3")
    seq, _ = store.record_sample(
        trip_id="t1",
        device_ref="DEV-07",
        observed_at=dt.datetime(2026, 6, 1, 9, 0, 0, tzinfo=dt.UTC),
        temp_mc=5000,
    )
    assert seq == 1
    store.mark_quarantined(trip_id="t1", seq=1, status="quarantined", error_code="http_422")
    assert store.pending_count("t1") == 0
    assert store.get_stats("t1")["quarantined"] == 1
    assert store.seal_final_seq("t1") == 1
    store.close()
