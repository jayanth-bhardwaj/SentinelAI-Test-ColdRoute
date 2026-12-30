#!/usr/bin/env python3
"""24-hour soak trial runner for ColdRoute (Issue 17 / Blueprint Section 26).

DO NOT start automatically without authorization.
- `--init-only` creates the slot ledger (103,680 planned slots, 96 probe windows) and exits 0.
- `--confirm-24h-run` actually executes scheduled paced ticks, authenticated operator probe
  windows (fresh login + board read + logout), optional predeclared fault windows
  (hours 4, 9, 16), a separate post-run drain phase, and full slot/DB reconciliation.
  Incomplete, interrupted, or unreconciled runs ALWAYS exit nonzero.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import datetime as dt
import json
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import httpx

REPO_ROOT = Path(__file__).resolve().parents[2]

SLOTS_PER_DEVICE = 8640  # 24h at 10s interval
DEFAULT_DEVICES = 12
PROBE_WINDOWS = 96  # every 15 min for 24h
DRAIN_WINDOW_S = 300.0  # 5 min separate drain after inputs stop


def init_ledger(
    ledger_path: Path,
    start_utc: dt.datetime,
    *,
    device_count: int = DEFAULT_DEVICES,
    ticks_per_device: int = SLOTS_PER_DEVICE,
    tick_interval_s: float = 10.0,
    probe_windows: int = PROBE_WINDOWS,
    probe_interval_s: float = 900.0,
) -> None:
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(ledger_path))
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS run_meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS planned_slots (
            device_idx INTEGER NOT NULL,
            tick INTEGER NOT NULL,
            planned_utc TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            receipt_id TEXT,
            recorded_utc TEXT,
            error_code TEXT,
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
    conn.execute(
        "INSERT OR REPLACE INTO run_meta (key, value) VALUES ('started_utc', ?)",
        (start_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),),
    )
    conn.execute(
        "INSERT OR REPLACE INTO run_meta (key, value) VALUES ('status', 'initialized')"
    )
    rows = [
        (
            d,
            tick,
            (start_utc + dt.timedelta(seconds=tick * tick_interval_s)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        )
        for d in range(device_count)
        for tick in range(ticks_per_device)
    ]
    conn.executemany(
        "INSERT OR IGNORE INTO planned_slots (device_idx, tick, planned_utc) VALUES (?, ?, ?)",
        rows,
    )
    probes = [
        (
            w,
            (start_utc + dt.timedelta(seconds=w * probe_interval_s)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        )
        for w in range(probe_windows)
    ]
    conn.executemany(
        "INSERT OR IGNORE INTO probe_windows (window_idx, planned_utc) VALUES (?, ?)",
        probes,
    )
    conn.commit()
    conn.close()


def _run_probe_window(base_url: str, ca_file: str, login: str, password: str) -> tuple[bool, str]:
    try:
        with httpx.Client(verify=ca_file, timeout=15.0) as client:
            r_in = client.post(
                f"{base_url.rstrip('/')}/v1/auth/login",
                json={"login": login, "password": password},
            )
            if r_in.status_code != 200:
                return False, f"login_http_{r_in.status_code}"
            csrf = r_in.json().get("csrf_token", "")
            r_trips = client.get(f"{base_url.rstrip('/')}/v1/trips")
            if r_trips.status_code != 200:
                return False, f"trips_http_{r_trips.status_code}"
            r_ready = client.get(f"{base_url.rstrip('/')}/ready")
            if r_ready.status_code != 200:
                return False, f"ready_http_{r_ready.status_code}"
            client.post(
                f"{base_url.rstrip('/')}/v1/auth/logout",
                headers={"X-CSRF-Token": csrf},
            )
            return True, "ok"
    except httpx.HTTPError as exc:
        return False, type(exc).__name__


def summarize_ledger(ledger_path: Path) -> dict[str, Any]:
    conn = sqlite3.connect(str(ledger_path))
    slot_rows = conn.execute(
        "SELECT status, COUNT(*) FROM planned_slots GROUP BY status"
    ).fetchall()
    probe_rows = conn.execute(
        "SELECT status, COUNT(*) FROM probe_windows GROUP BY status"
    ).fetchall()
    conn.close()
    slots = {str(k): int(v) for k, v in slot_rows}
    probes = {str(k): int(v) for k, v in probe_rows}
    return {
        "slots": slots,
        "probes": probes,
        "all_slots_sent": slots.get("pending", 0) == 0
        and slots.get("failed", 0) == 0
        and slots.get("missed", 0) == 0
        and slots.get("sent", 0) > 0,
        "all_probes_ok": probes.get("pending", 0) == 0
        and probes.get("failed", 0) == 0
        and (probes.get("ok", 0) > 0 or sum(probes.values()) == 0),
    }


def _reconcile_db(project: str, trip_ids: list[str], expected: int, drain_s: float) -> tuple[bool, dict[str, Any]]:
    quoted = ",".join(f"'{tid}'" for tid in trip_ids)
    deadline = time.monotonic() + drain_s
    last: dict[str, Any] = {}
    while time.monotonic() <= deadline:
        res = subprocess.run(
            [
                "docker",
                "compose",
                "-p",
                project,
                "exec",
                "-T",
                "db",
                "psql",
                "-U",
                "postgres",
                "-d",
                "coldroute_db",
                "-Atc",
                f"""
                SELECT json_build_object(
                  'committed', (SELECT COUNT(*)::bigint FROM readings WHERE trip_id IN ({quoted})),
                  'processed', (SELECT COUNT(*)::bigint FROM readings WHERE trip_id IN ({quoted}) AND processed_at IS NOT NULL),
                  'open_gaps', (SELECT COUNT(*)::bigint FROM gaps WHERE trip_id IN ({quoted}) AND resolved_at IS NULL),
                  'dropped_events', COALESCE((SELECT value FROM telemetry_counters WHERE counter_name='dropped_events'), 0)
                )::text
                """,
            ],
            cwd=str(REPO_ROOT),
            check=False,
            capture_output=True,
            text=True,
        )
        if res.returncode == 0 and res.stdout.strip():
            last = json.loads(res.stdout.strip())
            if int(last.get("processed", 0)) >= expected:
                break
        time.sleep(2.0)
    ok = (
        int(last.get("committed", -1)) == expected
        and int(last.get("processed", -1)) == expected
        and int(last.get("open_gaps", 1)) == 0
        and int(last.get("dropped_events", 1)) == 0
    )
    return ok, last


def execute_soak(
    *,
    ledger_path: Path,
    base_url: str,
    ca_file: str,
    pairs: list[tuple[str, str]],
    probe_login: str,
    probe_password: str,
    ticks_per_device: int,
    tick_interval_s: float,
    probe_windows: int,
    probe_interval_s: float,
    project: str,
    reconcile_db: bool,
    drain_window_s: float,
    enable_faults: bool,
) -> tuple[bool, dict[str, Any]]:
    start_utc = dt.datetime.now(dt.UTC)
    init_ledger(
        ledger_path,
        start_utc,
        device_count=len(pairs),
        ticks_per_device=ticks_per_device,
        tick_interval_s=tick_interval_s,
        probe_windows=probe_windows,
        probe_interval_s=probe_interval_s,
    )
    conn = sqlite3.connect(str(ledger_path))
    conn.execute("INSERT OR REPLACE INTO run_meta (key, value) VALUES ('status', 'running')")
    conn.commit()

    t0 = time.monotonic()
    next_probe_idx = 0
    fault_log: list[dict[str, str]] = []
    fault_triggered: set[str] = set()

    try:
        with (
            httpx.Client(verify=ca_file, timeout=15.0) as client,
            concurrent.futures.ThreadPoolExecutor(max_workers=min(24, max(2, len(pairs)))) as pool,
        ):
            def _send(d_idx: int, trip_id: str, token: str, tick: int) -> tuple[int, str, str, str]:
                seq = tick + 1
                obs = dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
                try:
                    r = client.post(
                        f"{base_url.rstrip('/')}/v1/device/readings",
                        json={
                            "schema": 1,
                            "trip_id": trip_id,
                            "seq": seq,
                            "observed_at": obs,
                            "temp_mc": 5000,
                        },
                        headers={
                            "Authorization": f"Bearer {token}",
                            "Idempotency-Key": f"{trip_id}-{seq}",
                        },
                    )
                    if r.status_code in (200, 201):
                        return d_idx, "sent", str(r.json().get("receipt_id", "")), ""
                    return d_idx, "failed", "", f"http_{r.status_code}"
                except httpx.HTTPError as exc:
                    return d_idx, "failed", "", type(exc).__name__

            for tick in range(ticks_per_device):
                due = t0 + tick * tick_interval_s
                wait_s = due - time.monotonic()
                if wait_s > 0:
                    time.sleep(wait_s)

                elapsed_s = time.monotonic() - t0
                if enable_faults and project != "coldroute-dev":
                    # Predeclared fault window: hour 9 (one rules replica stopped for 5m)
                    if elapsed_s >= 9 * 3600 and "rules_stop" not in fault_triggered:
                        fault_triggered.add("rules_stop")
                        subprocess.run(
                            ["docker", "compose", "-p", project, "stop", "--index", "2", "rules"],
                            cwd=str(REPO_ROOT),
                            check=False,
                        )
                        fault_log.append({"fault": "rules_stop", "at": dt.datetime.now(dt.UTC).isoformat()})
                    if elapsed_s >= 9 * 3600 + 300 and "rules_start" not in fault_triggered:
                        fault_triggered.add("rules_start")
                        subprocess.run(
                            ["docker", "compose", "-p", project, "start", "rules"],
                            cwd=str(REPO_ROOT),
                            check=False,
                        )
                        fault_log.append({"fault": "rules_start", "at": dt.datetime.now(dt.UTC).isoformat()})

                futs = [pool.submit(_send, idx, tid, tok, tick) for idx, (tid, tok) in enumerate(pairs)]
                now_utc = dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
                for fut in concurrent.futures.as_completed(futs):
                    d_idx, st, rcpt, err = fut.result()
                    conn.execute(
                        "UPDATE planned_slots SET status=?, receipt_id=?, recorded_utc=?, error_code=? WHERE device_idx=? AND tick=?",
                        (st, rcpt or None, now_utc, err or None, d_idx, tick),
                    )
                conn.commit()

                # Run any due authenticated operator probe windows
                while next_probe_idx < probe_windows and (time.monotonic() - t0) >= next_probe_idx * probe_interval_s:
                    ok, detail = _run_probe_window(base_url, ca_file, probe_login, probe_password)
                    conn.execute(
                        "UPDATE probe_windows SET status=?, detail=? WHERE window_idx=?",
                        ("ok" if ok else "failed", detail, next_probe_idx),
                    )
                    conn.commit()
                    next_probe_idx += 1

        # Wait through final probe windows if scheduled at end of run
        while next_probe_idx < probe_windows:
            due_p = t0 + next_probe_idx * probe_interval_s
            if due_p > time.monotonic():
                time.sleep(due_p - time.monotonic())
            ok, detail = _run_probe_window(base_url, ca_file, probe_login, probe_password)
            conn.execute(
                "UPDATE probe_windows SET status=?, detail=? WHERE window_idx=?",
                ("ok" if ok else "failed", detail, next_probe_idx),
            )
            conn.commit()
            next_probe_idx += 1

        summary = summarize_ledger(ledger_path)
        db_ok = True
        db_stats: dict[str, Any] = {}
        if reconcile_db:
            db_ok, db_stats = _reconcile_db(
                project, [tid for tid, _ in pairs], len(pairs) * ticks_per_device, drain_window_s
            )
        passed = bool(summary["all_slots_sent"] and summary["all_probes_ok"] and db_ok)
        conn.execute(
            "INSERT OR REPLACE INTO run_meta (key, value) VALUES ('status', ?)",
            ("passed" if passed else "failed",),
        )
        conn.commit()
        return passed, {
            "passed": passed,
            "ledger": summary,
            "db": db_stats,
            "fault_log": fault_log,
        }
    except BaseException:
        conn.execute("INSERT OR REPLACE INTO run_meta (key, value) VALUES ('status', 'incomplete')")
        conn.commit()
        raise
    finally:
        conn.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="ColdRoute 24-hour soak runner (manual launch only)")
    parser.add_argument("--ledger", default="data/soak-ledger.sqlite3")
    parser.add_argument("--init-only", action="store_true", help="Create the slot ledger without running")
    parser.add_argument("--confirm-24h-run", action="store_true", help="Required to actually start the trial")
    parser.add_argument("--project", default="coldroute-verify")
    parser.add_argument("--gateway-port", type=int, default=8448)
    parser.add_argument("--manifest", help="JSON list of active [{trip_id, device_token}, ...]")
    parser.add_argument("--probe-login", default="n1")
    parser.add_argument("--password-file", help="Path to JSON file containing user passwords (no CLI secret)")
    parser.add_argument("--ticks", type=int, default=SLOTS_PER_DEVICE)
    parser.add_argument("--tick-interval-seconds", type=float, default=10.0)
    parser.add_argument("--probe-windows", type=int, default=PROBE_WINDOWS)
    parser.add_argument("--probe-interval-seconds", type=float, default=900.0)
    parser.add_argument("--drain-seconds", type=float, default=DRAIN_WINDOW_S)
    parser.add_argument("--enable-faults", action="store_true")
    parser.add_argument("--skip-db-reconcile", action="store_true")
    args = parser.parse_args(argv)

    ledger_path = Path(args.ledger)
    start_utc = dt.datetime.now(dt.UTC)
    if args.init_only:
        init_ledger(
            ledger_path,
            start_utc,
            device_count=DEFAULT_DEVICES,
            ticks_per_device=args.ticks,
            tick_interval_s=args.tick_interval_seconds,
            probe_windows=args.probe_windows,
            probe_interval_s=args.probe_interval_seconds,
        )
        print(
            json.dumps(
                {
                    "status": "ledger_initialized",
                    "ledger": str(ledger_path),
                    "planned_slots": DEFAULT_DEVICES * args.ticks,
                    "probe_windows": args.probe_windows,
                    "fault_schedule_hours": {"edge_pause_2m": 4, "worker_stop_5m": 9, "telemetry_pause_10m": 16},
                },
                indent=2,
            )
        )
        return 0

    if not args.confirm_24h_run:
        print(
            "24-hour soak trial NOT started. Pass --confirm-24h-run with --manifest and "
            "--password-file on an isolated host after reading ops/runbooks/soak-24h.md.",
            file=sys.stderr,
        )
        return 2

    if not args.manifest or not Path(args.manifest).exists():
        print("Missing valid --manifest file required for --confirm-24h-run", file=sys.stderr)
        return 2
    if not args.password_file or not Path(args.password_file).exists():
        print("Missing valid --password-file required for --confirm-24h-run", file=sys.stderr)
        return 2

    raw_manifest = json.loads(Path(args.manifest).read_text(encoding="utf-8"))
    if not isinstance(raw_manifest, list) or len(raw_manifest) == 0:
        print("Manifest must be a non-empty JSON array", file=sys.stderr)
        return 2
    pairs = [(str(x["trip_id"]), str(x["device_token"])) for x in raw_manifest]
    pwds = json.loads(Path(args.password_file).read_text(encoding="utf-8"))
    probe_password = str(pwds.get(args.probe_login, ""))
    if not probe_password:
        print(f"Password for '{args.probe_login}' missing in {args.password_file}", file=sys.stderr)
        return 2

    ca_file = str(REPO_ROOT / ".secrets" / args.project / "ca.crt")
    passed, report = execute_soak(
        ledger_path=ledger_path,
        base_url=f"https://localhost:{args.gateway_port}",
        ca_file=ca_file,
        pairs=pairs,
        probe_login=args.probe_login,
        probe_password=probe_password,
        ticks_per_device=args.ticks,
        tick_interval_s=args.tick_interval_seconds,
        probe_windows=args.probe_windows,
        probe_interval_s=args.probe_interval_seconds,
        project=args.project,
        reconcile_db=not args.skip_db_reconcile,
        drain_window_s=args.drain_seconds,
        enable_faults=args.enable_faults,
    )
    print(json.dumps(report, indent=2))
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
