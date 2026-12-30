"""Durable SQLite offline spool with WAL, synchronous=FULL, and 20k slot capacity.

Upload ordering policy (Issue 08): strict head-of-line FIFO per trip.
If the lowest-sequence pending row is backing off (`next_retry_at > now`),
newer rows do NOT overtake it until it succeeds or is quarantined.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any

MAX_PENDING_SLOTS = 20_000
WARN_PENDING_THRESHOLD = int(MAX_PENDING_SLOTS * 0.8)  # 16,000
RECEIPT_RETENTION_HOURS = 48


def _canonical_digest(
    *, schema: int, trip_id: str, device_ref: str, seq: int, observed_at: str, temp_mc: int
) -> str:
    raw = json.dumps(
        {
            "schema": schema,
            "trip_id": trip_id.lower(),
            "device_ref": device_ref,
            "seq": seq,
            "observed_at": observed_at,
            "temp_mc": temp_mc,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class PendingSample:
    trip_id: str
    seq: int
    observed_at: str
    temp_mc: int
    payload_digest: str
    attempts: int
    idempotency_key: str


@dataclass(frozen=True)
class SavedAssignment:
    trip_id: str
    state: str
    interval_seconds: int
    final_seq: int | None
    updated_at: str


class EdgeStore:
    def __init__(
        self,
        db_path: str | Path,
        *,
        max_pending_slots: int = MAX_PENDING_SLOTS,
    ) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.max_pending_slots = max_pending_slots
        self.conn = sqlite3.connect(str(self.db_path), isolation_level=None, timeout=10.0)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA busy_timeout=5000;")
        self.conn.execute("PRAGMA journal_mode=WAL;")
        self.conn.execute("PRAGMA synchronous=FULL;")
        self.conn.execute("PRAGMA foreign_keys=ON;")
        self._init_schema()

    def _init_schema(self) -> None:
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS active_assignment (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                trip_id TEXT NOT NULL,
                state TEXT NOT NULL,
                interval_seconds INTEGER NOT NULL,
                final_seq INTEGER,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS trip_state (
                trip_id TEXT PRIMARY KEY,
                next_seq INTEGER NOT NULL,
                final_seq INTEGER,
                missed_intervals INTEGER NOT NULL DEFAULT 0,
                capacity_halted INTEGER NOT NULL DEFAULT 0,
                paused_auth INTEGER NOT NULL DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS samples (
                trip_id TEXT NOT NULL,
                seq INTEGER NOT NULL,
                observed_at TEXT NOT NULL,
                temp_mc INTEGER NOT NULL,
                payload_digest TEXT NOT NULL,
                status TEXT NOT NULL CHECK (status IN ('pending', 'uploaded', 'quarantined', 'conflict')),
                attempts INTEGER NOT NULL DEFAULT 0,
                next_retry_at TEXT,
                receipt_id TEXT,
                trace_id TEXT,
                last_error_code TEXT,
                created_at TEXT NOT NULL,
                uploaded_at TEXT,
                PRIMARY KEY (trip_id, seq)
            );

            CREATE INDEX IF NOT EXISTS ix_samples_pending
                ON samples (trip_id, seq) WHERE status = 'pending';

            CREATE TABLE IF NOT EXISTS receipts (
                trip_id TEXT NOT NULL,
                seq INTEGER NOT NULL,
                receipt_id TEXT NOT NULL,
                trace_id TEXT NOT NULL,
                status TEXT NOT NULL,
                received_at TEXT NOT NULL,
                PRIMARY KEY (trip_id, seq)
            );
            """
        )

    def close(self) -> None:
        self.conn.close()

    def save_active_assignment(
        self,
        *,
        trip_id: str,
        state: str,
        interval_seconds: int,
        final_seq: int | None = None,
    ) -> None:
        now_iso = dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            self.conn.execute(
                "INSERT OR IGNORE INTO trip_state (trip_id, next_seq) VALUES (?, 1)",
                (trip_id,),
            )
            self.conn.execute(
                """
                INSERT OR REPLACE INTO active_assignment
                    (id, trip_id, state, interval_seconds, final_seq, updated_at)
                VALUES (1, ?, ?, ?, ?, ?)
                """,
                (trip_id, state, max(1, int(interval_seconds)), final_seq, now_iso),
            )
            self.conn.execute("COMMIT")
        except Exception:
            self.conn.execute("ROLLBACK")
            raise

    def load_active_assignment(self) -> SavedAssignment | None:
        row = self.conn.execute(
            "SELECT trip_id, state, interval_seconds, final_seq, updated_at FROM active_assignment WHERE id = 1"
        ).fetchone()
        if row is None:
            return None
        return SavedAssignment(
            trip_id=str(row["trip_id"]),
            state=str(row["state"]),
            interval_seconds=int(row["interval_seconds"]),
            final_seq=int(row["final_seq"]) if row["final_seq"] is not None else None,
            updated_at=str(row["updated_at"]),
        )

    def clear_active_assignment(self, expected_trip_id: str | None = None) -> None:
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            if expected_trip_id is not None:
                self.conn.execute(
                    "DELETE FROM active_assignment WHERE id = 1 AND trip_id = ?",
                    (expected_trip_id,),
                )
            else:
                self.conn.execute("DELETE FROM active_assignment WHERE id = 1")
            self.conn.execute("COMMIT")
        except Exception:
            self.conn.execute("ROLLBACK")
            raise

    def ensure_trip(self, trip_id: str) -> None:
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            self.conn.execute(
                "INSERT OR IGNORE INTO trip_state (trip_id, next_seq) VALUES (?, 1)",
                (trip_id,),
            )
            self.conn.execute("COMMIT")
        except Exception:
            self.conn.execute("ROLLBACK")
            raise

    def get_trip_final_seq(self, trip_id: str) -> int | None:
        row = self.conn.execute(
            "SELECT final_seq FROM trip_state WHERE trip_id = ?", (trip_id,)
        ).fetchone()
        if row is None or row["final_seq"] is None:
            return None
        return int(row["final_seq"])

    def pending_trips(self) -> list[str]:
        rows = self.conn.execute(
            """
            SELECT trip_id, MIN(created_at) AS first_ts
            FROM samples
            WHERE status = 'pending'
            GROUP BY trip_id
            ORDER BY first_ts ASC, trip_id ASC
            """
        ).fetchall()
        return [str(r["trip_id"]) for r in rows]

    def pending_count(self, trip_id: str | None = None) -> int:
        if trip_id:
            row = self.conn.execute(
                "SELECT COUNT(*) FROM samples WHERE trip_id = ? AND status = 'pending'",
                (trip_id,),
            ).fetchone()
        else:
            row = self.conn.execute(
                "SELECT COUNT(*) FROM samples WHERE status = 'pending'"
            ).fetchone()
        return int(row[0]) if row else 0

    def is_paused_auth(self, trip_id: str) -> bool:
        row = self.conn.execute(
            "SELECT paused_auth FROM trip_state WHERE trip_id = ?", (trip_id,)
        ).fetchone()
        return bool(row and row["paused_auth"])

    def set_paused_auth(self, trip_id: str, paused: bool) -> None:
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            self.conn.execute(
                "INSERT OR IGNORE INTO trip_state (trip_id, next_seq) VALUES (?, 1)",
                (trip_id,),
            )
            self.conn.execute(
                "UPDATE trip_state SET paused_auth = ? WHERE trip_id = ?",
                (1 if paused else 0, trip_id),
            )
            self.conn.execute("COMMIT")
        except Exception:
            self.conn.execute("ROLLBACK")
            raise

    def increment_missed_intervals(self, trip_id: str, count: int = 1) -> None:
        if count <= 0:
            return
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            self.conn.execute(
                "INSERT OR IGNORE INTO trip_state (trip_id, next_seq) VALUES (?, 1)",
                (trip_id,),
            )
            self.conn.execute(
                "UPDATE trip_state SET missed_intervals = missed_intervals + ? WHERE trip_id = ?",
                (int(count), trip_id),
            )
            self.conn.execute("COMMIT")
        except Exception:
            self.conn.execute("ROLLBACK")
            raise

    def record_sample(
        self,
        *,
        trip_id: str,
        device_ref: str,
        observed_at: dt.datetime,
        temp_mc: int,
    ) -> tuple[int | None, str]:
        """Atomically persist sample and increment next_seq in one SQLite transaction.

        Returns (seq, status) where status is 'recorded', 'warning_capacity',
        'buffer_full', or 'sealed'.
        """
        obs_utc = (
            observed_at.replace(tzinfo=dt.UTC)
            if observed_at.tzinfo is None
            else observed_at.astimezone(dt.UTC)
        )
        obs_iso = obs_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
        now_iso = dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

        self.conn.execute("BEGIN IMMEDIATE")
        try:
            self.conn.execute(
                "INSERT OR IGNORE INTO trip_state (trip_id, next_seq) VALUES (?, 1)",
                (trip_id,),
            )
            row = self.conn.execute(
                "SELECT next_seq, final_seq FROM trip_state WHERE trip_id = ?",
                (trip_id,),
            ).fetchone()
            if row["final_seq"] is not None:
                # Issue 03: never write beyond a sealed final sequence.
                self.conn.execute("COMMIT")
                return None, "sealed"

            pending_total = int(
                self.conn.execute(
                    "SELECT COUNT(*) FROM samples WHERE status = 'pending'"
                ).fetchone()[0]
            )
            if pending_total >= self.max_pending_slots:
                self.conn.execute(
                    "UPDATE trip_state SET missed_intervals = missed_intervals + 1, capacity_halted = 1 WHERE trip_id = ?",
                    (trip_id,),
                )
                self.conn.execute("COMMIT")
                return None, "buffer_full"

            seq = int(row["next_seq"])
            digest = _canonical_digest(
                schema=1,
                trip_id=trip_id,
                device_ref=device_ref,
                seq=seq,
                observed_at=obs_iso,
                temp_mc=temp_mc,
            )
            self.conn.execute(
                """
                INSERT INTO samples (trip_id, seq, observed_at, temp_mc, payload_digest, status, created_at)
                VALUES (?, ?, ?, ?, ?, 'pending', ?)
                """,
                (trip_id, seq, obs_iso, int(temp_mc), digest, now_iso),
            )
            self.conn.execute(
                "UPDATE trip_state SET next_seq = ?, capacity_halted = 0 WHERE trip_id = ?",
                (seq + 1, trip_id),
            )
            self.conn.execute("COMMIT")
            warn_threshold = int(self.max_pending_slots * 0.8)
            status = "warning_capacity" if pending_total + 1 >= warn_threshold else "recorded"
            return seq, status
        except Exception:
            self.conn.execute("ROLLBACK")
            raise

    def oldest_pending(self, trip_id: str, now: dt.datetime | None = None) -> PendingSample | None:
        """Return the lowest-sequence pending sample if it is due (strict head-of-line order).

        If the oldest pending row is still backing off (`next_retry_at > now`), returns None
        so newer rows cannot overtake it.
        """
        now_utc = (now or dt.datetime.now(dt.UTC)).astimezone(dt.UTC)
        now_iso = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
        row = self.conn.execute(
            """
            SELECT trip_id, seq, observed_at, temp_mc, payload_digest, attempts, next_retry_at
            FROM samples
            WHERE trip_id = ? AND status = 'pending'
            ORDER BY seq ASC
            LIMIT 1
            """,
            (trip_id,),
        ).fetchone()
        if row is None:
            return None
        next_retry = row["next_retry_at"]
        if next_retry is not None and str(next_retry) > now_iso:
            return None
        return PendingSample(
            trip_id=str(row["trip_id"]),
            seq=int(row["seq"]),
            observed_at=str(row["observed_at"]),
            temp_mc=int(row["temp_mc"]),
            payload_digest=str(row["payload_digest"]),
            attempts=int(row["attempts"]),
            idempotency_key=f"{row['trip_id']}-{row['seq']}",
        )

    def mark_uploaded(
        self,
        *,
        trip_id: str,
        seq: int,
        receipt_id: str,
        trace_id: str,
        status: str,
    ) -> None:
        now_iso = dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            self.conn.execute(
                """
                UPDATE samples
                SET status = 'uploaded', receipt_id = ?, trace_id = ?, uploaded_at = ?, last_error_code = NULL
                WHERE trip_id = ? AND seq = ?
                """,
                (receipt_id, trace_id, now_iso, trip_id, seq),
            )
            self.conn.execute(
                """
                INSERT OR REPLACE INTO receipts (trip_id, seq, receipt_id, trace_id, status, received_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (trip_id, seq, receipt_id, trace_id, status, now_iso),
            )
            self.conn.execute("COMMIT")
        except Exception:
            self.conn.execute("ROLLBACK")
            raise

    def mark_retry(
        self, *, trip_id: str, seq: int, retry_delay_seconds: float, error_code: str
    ) -> None:
        next_at = (
            dt.datetime.now(dt.UTC) + dt.timedelta(seconds=retry_delay_seconds)
        ).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            self.conn.execute(
                """
                UPDATE samples
                SET attempts = attempts + 1, next_retry_at = ?, last_error_code = ?
                WHERE trip_id = ? AND seq = ?
                """,
                (next_at, error_code[:64], trip_id, seq),
            )
            self.conn.execute("COMMIT")
        except Exception:
            self.conn.execute("ROLLBACK")
            raise

    def mark_quarantined(self, *, trip_id: str, seq: int, status: str, error_code: str) -> None:
        assert status in ("quarantined", "conflict")
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            self.conn.execute(
                """
                UPDATE samples
                SET status = ?, attempts = attempts + 1, last_error_code = ?
                WHERE trip_id = ? AND seq = ?
                """,
                (status, error_code[:64], trip_id, seq),
            )
            self.conn.execute("COMMIT")
        except Exception:
            self.conn.execute("ROLLBACK")
            raise

    def prune_old_receipts(self, retention_hours: int = RECEIPT_RETENTION_HOURS) -> int:
        cutoff = (
            dt.datetime.now(dt.UTC) - dt.timedelta(hours=retention_hours)
        ).strftime("%Y-%m-%dT%H:%M:%SZ")
        cur = self.conn.execute("DELETE FROM receipts WHERE received_at < ?", (cutoff,))
        return int(cur.rowcount or 0)

    def prune_uploaded_samples(self, retention_hours: int = RECEIPT_RETENTION_HOURS) -> int:
        """Issue 27: prune only uploaded samples older than retention; never touch pending/quarantined/conflict."""
        cutoff = (
            dt.datetime.now(dt.UTC) - dt.timedelta(hours=retention_hours)
        ).strftime("%Y-%m-%dT%H:%M:%SZ")
        cur = self.conn.execute(
            "DELETE FROM samples WHERE status = 'uploaded' AND uploaded_at IS NOT NULL AND uploaded_at < ?",
            (cutoff,),
        )
        return int(cur.rowcount or 0)

    def get_stats(self, trip_id: str | None = None) -> dict[str, Any]:
        if trip_id is not None:
            rows = self.conn.execute(
                "SELECT status, COUNT(*) AS cnt FROM samples WHERE trip_id = ? GROUP BY status",
                (trip_id,),
            ).fetchall()
            missed = self.conn.execute(
                "SELECT COALESCE(SUM(missed_intervals), 0) FROM trip_state WHERE trip_id = ?",
                (trip_id,),
            ).fetchone()[0]
        else:
            rows = self.conn.execute(
                "SELECT status, COUNT(*) AS cnt FROM samples GROUP BY status"
            ).fetchall()
            missed = self.conn.execute(
                "SELECT COALESCE(SUM(missed_intervals), 0) FROM trip_state"
            ).fetchone()[0]
        counts = {"pending": 0, "uploaded": 0, "quarantined": 0, "conflict": 0}
        for r in rows:
            counts[str(r["status"])] = int(r["cnt"])
        return {**counts, "missed_intervals": int(missed or 0)}

    def seal_final_seq(self, trip_id: str, final_seq: int | None = None) -> int:
        """Seal a trip once. Rejects re-sealing to a different number or below stored seq."""
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            self.conn.execute(
                "INSERT OR IGNORE INTO trip_state (trip_id, next_seq) VALUES (?, 1)",
                (trip_id,),
            )
            row = self.conn.execute(
                "SELECT next_seq, final_seq FROM trip_state WHERE trip_id = ?", (trip_id,)
            ).fetchone()
            highest_stored = max(0, int(row["next_seq"]) - 1)
            existing_seal = int(row["final_seq"]) if row["final_seq"] is not None else None
            target = highest_stored if final_seq is None else int(final_seq)

            if target < highest_stored:
                raise ValueError(
                    f"Cannot seal trip {trip_id} at {target} below highest recorded seq {highest_stored}"
                )
            if existing_seal is not None:
                if existing_seal != target:
                    raise ValueError(
                        f"Trip {trip_id} already sealed at {existing_seal}; cannot re-seal at {target}"
                    )
                self.conn.execute("COMMIT")
                return existing_seal

            self.conn.execute(
                "UPDATE trip_state SET final_seq = ? WHERE trip_id = ?", (target, trip_id)
            )
            self.conn.execute("COMMIT")
            return target
        except Exception:
            self.conn.execute("ROLLBACK")
            raise
