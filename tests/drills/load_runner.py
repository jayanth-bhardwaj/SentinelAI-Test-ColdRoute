#!/usr/bin/env python3
"""Opt-in paced baseline (L01) and burst (L02) load runner for ColdRoute (Issues 18-20).

Requires explicit --enable-load flag. Validates manifest strictly before sending,
paces submissions against monotonic deadlines, and reconciles committed/processed
business rows and latency/drain budgets against PostgreSQL.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import datetime as dt
import json
import math
import statistics
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import httpx

REPO_ROOT = Path(__file__).resolve().parents[2]

BASELINE_DEVICES = 12
BASELINE_TICKS = 180
BASELINE_INTERVAL_S = 10.0
BASELINE_P95_INTAKE_MS = 300.0
BASELINE_P95_PROCESS_MS = 5000.0

BURST_DEVICES = 100
BURST_TICKS = 60
BURST_INTERVAL_S = 1.0
BURST_DRAIN_MAX_S = 120.0


def _p95(values: list[float]) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = max(0, min(len(ordered) - 1, math.ceil(0.95 * len(ordered)) - 1))
    return round(ordered[idx], 2)


def load_and_validate_manifest(
    manifest_path: Path | None,
    *,
    mode: str,
    allow_custom_count: bool = False,
) -> list[tuple[str, str]]:
    """Reject absent, empty, malformed, duplicate, or wrong-sized manifests (Issue 19)."""
    if manifest_path is None:
        raise ValueError("Missing required --manifest file")
    if not manifest_path.exists():
        raise ValueError(f"Manifest file does not exist: {manifest_path}")
    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"Invalid manifest JSON: {exc}") from exc
    if not isinstance(raw, list) or len(raw) == 0:
        raise ValueError("Manifest must be a non-empty JSON array of {trip_id, device_token}")

    pairs: list[tuple[str, str]] = []
    seen_trips: set[str] = set()
    seen_tokens: set[str] = set()
    for idx, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ValueError(f"Manifest entry {idx} must be an object")
        tid = item.get("trip_id")
        tok = item.get("device_token")
        if not isinstance(tid, str) or not tid.strip():
            raise ValueError(f"Manifest entry {idx} missing valid trip_id")
        if not isinstance(tok, str) or not tok.strip():
            raise ValueError(f"Manifest entry {idx} missing valid device_token")
        tid_c, tok_c = tid.strip(), tok.strip()
        if tid_c in seen_trips:
            raise ValueError(f"Duplicate trip_id in manifest: {tid_c}")
        if tok_c in seen_tokens:
            raise ValueError(f"Duplicate device_token in manifest at index {idx}")
        seen_trips.add(tid_c)
        seen_tokens.add(tok_c)
        pairs.append((tid_c, tok_c))

    expected_count = BASELINE_DEVICES if mode == "baseline" else BURST_DEVICES
    if not allow_custom_count and len(pairs) != expected_count:
        raise ValueError(
            f"Mode '{mode}' requires exactly {expected_count} unique devices, got {len(pairs)}"
        )
    return pairs


def verify_fresh_assignments(
    *,
    client: httpx.Client,
    base_url: str,
    pairs: list[tuple[str, str]],
) -> None:
    """Confirm every manifest entry has an active assignment at starting seq 0 (Issue 19)."""
    for tid, tok in pairs:
        r = client.get(
            f"{base_url.rstrip('/')}/v1/device/assignment",
            headers={"Authorization": f"Bearer {tok}"},
        )
        if r.status_code != 200:
            raise ValueError(f"Assignment check failed for trip {tid}: HTTP {r.status_code}")
        assignment = (r.json() or {}).get("assignment")
        if not isinstance(assignment, dict):
            raise ValueError(f"No active assignment for trip {tid}")
        if str(assignment.get("trip_id")) != tid:
            raise ValueError(f"Device token does not match trip {tid}")
        if assignment.get("state") != "active":
            raise ValueError(f"Trip {tid} is not active (state={assignment.get('state')})")
        if int(assignment.get("last_received_seq", -1)) != 0:
            raise ValueError(
                f"Trip {tid} is not fresh (last_received_seq={assignment.get('last_received_seq')}); "
                "refusing to mix reruns with old data"
            )


def _psql_json(project: str, sql: str, db_name: str = "coldroute_db") -> list[dict[str, Any]]:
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
            db_name,
            "-Atc",
            sql,
        ],
        cwd=str(REPO_ROOT),
        check=True,
        capture_output=True,
        text=True,
    )
    out = res.stdout.strip()
    return json.loads(out) if out else []


def reconcile_processing(
    *,
    project: str,
    trip_ids: list[str],
    expected_total: int,
    drain_timeout_s: float,
) -> dict[str, Any]:
    """Wait for all accepted rows to finish worker evaluation and measure processing p95."""
    quoted = ",".join(f"'{tid}'" for tid in trip_ids)
    t_drain_start = time.monotonic()
    deadline = t_drain_start + drain_timeout_s
    last_stats: dict[str, Any] = {}
    while time.monotonic() <= deadline:
        rows = _psql_json(
            project,
            f"""
            SELECT json_agg(row_to_json(t)) FROM (
              SELECT
                COUNT(*)::bigint AS committed,
                COUNT(*) FILTER (WHERE processed_at IS NOT NULL)::bigint AS processed,
                COALESCE(
                  ROUND((percentile_cont(0.95) WITHIN GROUP (
                    ORDER BY EXTRACT(EPOCH FROM (processed_at - received_at)) * 1000.0
                  ) FILTER (WHERE processed_at IS NOT NULL))::numeric, 2),
                  0
                ) AS p95_process_ms
              FROM readings
              WHERE trip_id IN ({quoted})
            ) t
            """,
        )
        if rows:
            last_stats = rows[0]
            if int(last_stats.get("processed", 0)) >= expected_total:
                break
        time.sleep(1.0)
    drain_s = round(time.monotonic() - t_drain_start, 2)
    return {
        "committed": int(last_stats.get("committed", 0)),
        "processed": int(last_stats.get("processed", 0)),
        "p95_process_ms": float(last_stats.get("p95_process_ms", 0.0)),
        "drain_s": drain_s,
    }


def run_paced(
    *,
    client: httpx.Client,
    base_url: str,
    device_tokens: list[tuple[str, str]],
    ticks: int,
    interval_s: float,
) -> dict[str, Any]:
    """Execute monotonic-deadline paced ingestion across all devices (Issue 18)."""
    latencies_ms: list[float] = []
    errors = 0
    accepted = 0
    duplicates = 0
    max_drift_s = 0.0
    started_utc = dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    t0 = time.monotonic()

    def _send(trip_id: str, token: str, seq: int) -> tuple[int, float]:
        start = time.monotonic()
        obs = dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        r = client.post(
            f"{base_url.rstrip('/')}/v1/device/readings",
            json={"schema": 1, "trip_id": trip_id, "seq": seq, "observed_at": obs, "temp_mc": 5000},
            headers={
                "Authorization": f"Bearer {token}",
                "Idempotency-Key": f"{trip_id}-{seq}",
            },
        )
        return r.status_code, (time.monotonic() - start) * 1000.0

    with concurrent.futures.ThreadPoolExecutor(
        max_workers=min(50, max(2, len(device_tokens)))
    ) as pool:
        for tick in range(1, ticks + 1):
            due = t0 + (tick - 1) * interval_s
            wait_s = due - time.monotonic()
            if wait_s > 0:
                time.sleep(wait_s)
            drift = max(0.0, time.monotonic() - due)
            max_drift_s = max(max_drift_s, drift)

            futs = [pool.submit(_send, tid, tok, tick) for (tid, tok) in device_tokens]
            for f in concurrent.futures.as_completed(futs):
                try:
                    code, ms = f.result()
                    latencies_ms.append(ms)
                    if code == 201:
                        accepted += 1
                    elif code == 200:
                        duplicates += 1
                    else:
                        errors += 1
                except Exception:
                    errors += 1

    elapsed = round(time.monotonic() - t0, 2)
    return {
        "started_utc": started_utc,
        "expected_new": len(device_tokens) * ticks,
        "accepted": accepted,
        "duplicates": duplicates,
        "errors": errors,
        "elapsed_s": elapsed,
        "max_schedule_drift_s": round(max_drift_s, 3),
        "p50_ms": round(statistics.median(latencies_ms), 2) if latencies_ms else 0.0,
        "p95_ms": _p95(latencies_ms),
    }


def evaluate_criteria(
    *,
    mode: str,
    send_summary: dict[str, Any],
    db_summary: dict[str, Any] | None,
) -> tuple[bool, list[str]]:
    """Enforce business integrity, latency, and drain targets (Issue 20)."""
    failures: list[str] = []
    expected = int(send_summary["expected_new"])
    if int(send_summary["accepted"]) != expected:
        failures.append(f"accepted={send_summary['accepted']} != expected_new={expected}")
    if int(send_summary["duplicates"]) != 0:
        failures.append(f"unexpected duplicates={send_summary['duplicates']} on fresh run")
    if int(send_summary["errors"]) != 0:
        failures.append(f"http_errors={send_summary['errors']}")

    if db_summary is not None:
        if int(db_summary["committed"]) != expected:
            failures.append(f"db_committed={db_summary['committed']} != {expected}")
        if int(db_summary["processed"]) != expected:
            failures.append(f"db_processed={db_summary['processed']} != {expected}")
        if mode == "baseline":
            if float(send_summary["p95_ms"]) >= BASELINE_P95_INTAKE_MS:
                failures.append(
                    f"intake_p95_ms={send_summary['p95_ms']} >= {BASELINE_P95_INTAKE_MS}"
                )
            if float(db_summary["p95_process_ms"]) >= BASELINE_P95_PROCESS_MS:
                failures.append(
                    f"process_p95_ms={db_summary['p95_process_ms']} >= {BASELINE_P95_PROCESS_MS}"
                )
        elif mode == "burst":
            if float(db_summary["drain_s"]) > BURST_DRAIN_MAX_S:
                failures.append(f"burst_drain_s={db_summary['drain_s']} > {BURST_DRAIN_MAX_S}")
    return len(failures) == 0, failures


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Opt-in ColdRoute paced load runner (L01/L02)")
    parser.add_argument("--enable-load", action="store_true", help="Explicit opt-in switch")
    parser.add_argument("--mode", choices=["baseline", "burst"], required=True)
    parser.add_argument("--project", default="coldroute-verify")
    parser.add_argument("--gateway-port", type=int, default=8448)
    parser.add_argument("--manifest", help="JSON file listing [{trip_id, device_token}, ...]")
    parser.add_argument("--ticks", type=int, default=0, help="Override ticks (for smoke testing)")
    parser.add_argument("--interval-seconds", type=float, default=0.0, help="Override interval seconds")
    parser.add_argument("--allow-custom-count", action="store_true", help="Allow non-standard device count for smoke checks")
    parser.add_argument("--skip-db-reconcile", action="store_true", help="Skip Docker psql reconciliation")
    args = parser.parse_args(argv)

    if not args.enable_load:
        print("Refusing to run without --enable-load", file=sys.stderr)
        return 2

    try:
        pairs = load_and_validate_manifest(
            Path(args.manifest) if args.manifest else None,
            mode=args.mode,
            allow_custom_count=args.allow_custom_count,
        )
    except ValueError as exc:
        print(f"Manifest validation failed: {exc}", file=sys.stderr)
        return 2

    ticks = args.ticks or (BASELINE_TICKS if args.mode == "baseline" else BURST_TICKS)
    interval_s = args.interval_seconds or (
        BASELINE_INTERVAL_S if args.mode == "baseline" else BURST_INTERVAL_S
    )
    ca_file = str(REPO_ROOT / ".secrets" / args.project / "ca.crt")
    base_url = f"https://localhost:{args.gateway_port}"

    with httpx.Client(verify=ca_file, timeout=15.0) as client:
        try:
            verify_fresh_assignments(client=client, base_url=base_url, pairs=pairs)
        except ValueError as exc:
            print(f"Pre-flight check failed: {exc}", file=sys.stderr)
            return 2
        send_summary = run_paced(
            client=client,
            base_url=base_url,
            device_tokens=pairs,
            ticks=ticks,
            interval_s=interval_s,
        )

    db_summary = None
    if not args.skip_db_reconcile:
        db_summary = reconcile_processing(
            project=args.project,
            trip_ids=[tid for tid, _ in pairs],
            expected_total=send_summary["expected_new"],
            drain_timeout_s=BURST_DRAIN_MAX_S,
        )

    passed, failures = evaluate_criteria(
        mode=args.mode,
        send_summary=send_summary,
        db_summary=db_summary,
    )
    print(
        json.dumps(
            {
                "mode": args.mode,
                "passed": passed,
                "failures": failures,
                "send": send_summary,
                "db": db_summary,
            },
            indent=2,
        )
    )
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
