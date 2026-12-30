#!/usr/bin/env python3
"""Opt-in baseline (2160) and burst (6000) load runner for ColdRoute (section 26).

Requires explicit --enable-load flag to avoid accidental load against shared hosts
or SentinelAI quotas.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import datetime as dt
import json
import math
import statistics
import sys
import time
from pathlib import Path

import httpx

REPO_ROOT = Path(__file__).resolve().parents[2]


def _p95(values: list[float]) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = max(0, min(len(ordered) - 1, math.ceil(0.95 * len(ordered)) - 1))
    return round(ordered[idx], 2)


def run_burst(
    *,
    base_url: str,
    ca_file: str,
    device_tokens: list[tuple[str, str]],
    per_device: int,
) -> dict:
    """Send concurrent bursts across active (trip_id, device_token) pairs."""
    latencies_ms: list[float] = []
    errors = 0
    accepted = 0
    duplicates = 0
    t0 = time.monotonic()

    with httpx.Client(verify=ca_file, timeout=15.0) as client:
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

        with concurrent.futures.ThreadPoolExecutor(max_workers=min(50, len(device_tokens) * 2)) as pool:
            futs = [
                pool.submit(_send, tid, tok, seq)
                for seq in range(1, per_device + 1)
                for (tid, tok) in device_tokens
            ]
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
        "total_requests": len(device_tokens) * per_device,
        "accepted": accepted,
        "duplicates": duplicates,
        "errors": errors,
        "elapsed_s": elapsed,
        "p50_ms": round(statistics.median(latencies_ms), 2) if latencies_ms else 0.0,
        "p95_ms": _p95(latencies_ms),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Opt-in ColdRoute load runner (baseline/burst)")
    parser.add_argument("--enable-load", action="store_true", required=True, help="Explicit opt-in switch")
    parser.add_argument("--mode", choices=["baseline", "burst"], required=True)
    parser.add_argument("--project", default="coldroute-verify")
    parser.add_argument("--gateway-port", type=int, default=8448)
    parser.add_argument("--manifest", help="JSON file listing [{trip_id, device_token}, ...]")
    args = parser.parse_args(argv)

    if not args.enable_load:
        print("Refusing to run without --enable-load", file=sys.stderr)
        return 2
    if not args.manifest:
        print(
            "Provide --manifest pointing to active synthetic (trip_id, device_token) pairs.\n"
            "Baseline target: 12 devices x 180 ticks (10s interval) = 2,160 samples.\n"
            "Burst target: 100 devices x 60 ticks (1s interval) = 6,000 samples."
        )
        return 0

    pairs = [(p["trip_id"], p["device_token"]) for p in json.loads(Path(args.manifest).read_text(encoding="utf-8"))]
    ca_file = str(REPO_ROOT / ".secrets" / args.project / "ca.crt")
    per_device = 180 if args.mode == "baseline" else 60
    summary = run_burst(
        base_url=f"https://localhost:{args.gateway_port}",
        ca_file=ca_file,
        device_tokens=pairs,
        per_device=per_device,
    )
    print(json.dumps({"mode": args.mode, **summary}, indent=2))
    return 0 if summary["errors"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
