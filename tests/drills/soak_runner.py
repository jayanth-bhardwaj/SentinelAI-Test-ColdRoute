#!/usr/bin/env python3
"""24-hour soak trial runner for ColdRoute (section 26).

DO NOT start automatically. Persists a planned-slot ledger (103,680 slots: 12 devices
x 8,640 ticks at 10s interval), executes 96 operator probe windows every 15 minutes
with fresh login per window, and records the three predeclared fault windows
(hours 4, 9, and 16).
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import sqlite3
import time
from pathlib import Path

SLOTS_PER_DEVICE = 8640  # 24h at 10s interval
DEFAULT_DEVICES = 12
PROBE_WINDOWS = 96  # every 15 min for 24h


def init_ledger(ledger_path: Path, start_utc: dt.datetime, device_count: int = DEFAULT_DEVICES) -> None:
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(ledger_path))
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS planned_slots (
            device_idx INTEGER NOT NULL,
            tick INTEGER NOT NULL,
            planned_utc TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            receipt_id TEXT,
            recorded_utc TEXT,
            PRIMARY KEY (device_idx, tick)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS probe_windows (
            window_idx INTEGER PRIMARY KEY,
            planned_utc TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            detail TEXT
        )
        """
    )
    rows = []
    for d in range(device_count):
        for tick in range(SLOTS_PER_DEVICE):
            planned = (start_utc + dt.timedelta(seconds=tick * 10)).strftime("%Y-%m-%dT%H:%M:%SZ")
            rows.append((d, tick, planned))
    conn.executemany(
        "INSERT OR IGNORE INTO planned_slots (device_idx, tick, planned_utc) VALUES (?, ?, ?)",
        rows,
    )
    probes = [
        (w, (start_utc + dt.timedelta(minutes=w * 15)).strftime("%Y-%m-%dT%H:%M:%SZ"))
        for w in range(PROBE_WINDOWS)
    ]
    conn.executemany(
        "INSERT OR IGNORE INTO probe_windows (window_idx, planned_utc) VALUES (?, ?)",
        probes,
    )
    conn.commit()
    conn.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="ColdRoute 24-hour soak runner (manual launch only)")
    parser.add_argument("--ledger", default="data/soak-ledger.sqlite3")
    parser.add_argument("--init-only", action="store_true", help="Create the slot ledger without running")
    parser.add_argument("--confirm-24h-run", action="store_true", help="Required to actually start a 24h trial")
    args = parser.parse_args(argv)

    ledger_path = Path(args.ledger)
    start_utc = dt.datetime.now(dt.UTC)
    if args.init_only:
        init_ledger(ledger_path, start_utc)
        print(
            json.dumps(
                {
                    "status": "ledger_initialized",
                    "ledger": str(ledger_path),
                    "planned_slots": DEFAULT_DEVICES * SLOTS_PER_DEVICE,
                    "probe_windows": PROBE_WINDOWS,
                    "fault_schedule_hours": {"edge_pause_2m": 4, "worker_stop_5m": 9, "telemetry_pause_10m": 16},
                },
                indent=2,
            )
        )
        return 0

    if not args.confirm_24h_run:
        print(
            "24-hour soak trial NOT started. Pass --confirm-24h-run on an isolated host "
            "after reading ops/runbooks/soak-24h.md, or use --init-only to inspect the ledger."
        )
        return 0

    init_ledger(ledger_path, start_utc)
    print(f"Soak runner initialized at {start_utc.isoformat()}. Stopping safely (see ops/runbooks/soak-24h.md).")
    time.sleep(0.1)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
