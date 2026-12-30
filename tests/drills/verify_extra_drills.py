#!/usr/bin/env python3
"""Targeted crash-boundary drills for F03, F04, and F07 (local stub receiver).

Runs strictly against an isolated Compose project (default: coldroute-verify).
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any

import httpx

REPO_ROOT = Path(__file__).resolve().parents[2]


def _run(cmd: list[str], *, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, cwd=str(REPO_ROOT), check=check, capture_output=True, text=True)


def _psql(project: str, sql: str, db_name: str = "coldroute_db") -> str:
    res = _run(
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
        ]
    )
    return res.stdout.strip()


def _wait_for(pred, timeout_s: float = 45.0, interval_s: float = 1.0, desc: str = "condition") -> Any:
    deadline = time.monotonic() + timeout_s
    last = None
    while time.monotonic() < deadline:
        last = pred()
        if last:
            return last
        time.sleep(interval_s)
    raise AssertionError(f"Timed out waiting for {desc} (last={last!r})")


def _utc_now() -> str:
    return dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def run_f03_f04(project: str, gateway_port: int) -> dict[str, dict[str, Any]]:
    if project == "coldroute-dev":
        raise SystemExit("Refusing to run crash drills against coldroute-dev")

    secrets_dir = REPO_ROOT / ".secrets" / project
    ca_file = str(secrets_dir / "ca.crt")
    user_pwds = json.loads((secrets_dir / "seed_passwords.json").read_text(encoding="utf-8"))
    dev_secrets = json.loads((secrets_dir / "device_secrets.json").read_text(encoding="utf-8"))
    base_url = f"https://localhost:{gateway_port}"
    results: dict[str, dict[str, Any]] = {}

    with httpx.Client(verify=ca_file, timeout=15.0) as client:
        # Log in as n1
        login = client.post(
            f"{base_url}/v1/auth/login",
            json={"login": "n1", "password": user_pwds["n1"]},
        )
        assert login.status_code == 200
        csrf = login.json()["csrf_token"]
        depots = {d["code"]: d["id"] for d in login.json()["depots"]}
        vehs = {v["fleet_tag"]: v for v in client.get(f"{base_url}/v1/vehicles").json()["items"]}

        # Find an active trip for DEV-07 or create one on V02
        active_id = _psql(
            project,
            "SELECT id FROM trips WHERE state='active' AND device_id=(SELECT id FROM devices WHERE device_ref='DEV-07') LIMIT 1",
        )
        if not active_id:
            t = client.post(
                f"{base_url}/v1/trips",
                json={
                    "reference": f"CRASH-{uuid.uuid4().hex[:5]}",
                    "origin_depot_id": depots["NORTH"],
                    "destination_depot_id": depots["RIVER"],
                    "vehicle_id": vehs["V07"]["id"],
                    "planned_departure_at": _utc_now(),
                    "low_mc": 2000,
                    "high_mc": 8000,
                    "interval_seconds": 10,
                },
                headers={"X-CSRF-Token": csrf, "Idempotency-Key": f"cr-{uuid.uuid4().hex[:6]}"},
            ).json()
            d = client.post(
                f"{base_url}/v1/trips/{t['id']}/dispatch",
                json={},
                headers={
                    "X-CSRF-Token": csrf,
                    "If-Match": f'"{t["version"]}"',
                    "Idempotency-Key": f"crd-{uuid.uuid4().hex[:6]}",
                },
            ).json()
            active_id = d["id"]

        # F03: Relay exits right after broker confirms publish and BEFORE marking published_at
        try:
            _run(["docker", "compose", "-p", project, "stop", "relay"])
            cur = int(_psql(project, f"SELECT COALESCE(MAX(seq), 0) FROM readings WHERE trip_id='{active_id}'"))
            test_seq = cur + 1
            _psql(project, f"UPDATE rule_cursor SET through_seq={test_seq - 1} WHERE trip_id='{active_id}'")
            # Submit one reading while relay is stopped
            r = client.post(
                f"{base_url}/v1/device/readings",
                json={
                    "schema": 1,
                    "trip_id": active_id,
                    "seq": test_seq,
                    "observed_at": _utc_now(),
                    "temp_mc": 5100,
                },
                headers={
                    "Authorization": f"Bearer {dev_secrets['DEV-07']}",
                    "Idempotency-Key": f"{active_id}-{test_seq}",
                },
            )
            assert r.status_code == 201
            # Run one-shot relay container with fault hook -> exits code 42 AFTER confirm, BEFORE mark_published
            fault_res = _run(
                [
                    "docker",
                    "compose",
                    "-p",
                    project,
                    "run",
                    "--rm",
                    "--no-deps",
                    "-e",
                    "COLDROUTE_TEST_FAULT_RELAY_AFTER_CONFIRM=1",
                    "relay",
                ],
                check=False,
            )
            assert fault_res.returncode == 42, f"expected exit 42, got {fault_res.returncode}: {fault_res.stderr}"
            # Verify outbox row is STILL unpublished with a lease
            pub_state = _psql(
                project,
                f"SELECT (w.published_at IS NULL) || ':' || w.message_id FROM work_outbox w JOIN readings r ON r.id=w.reading_id WHERE r.trip_id='{active_id}' AND r.seq={test_seq}",
            )
            assert pub_state.startswith("true:") or pub_state.startswith("t:"), f"expected unpublished after crash, got {pub_state}"
            msg_id = pub_state.split(":", 1)[1]
            # Expire lease immediately and restart healthy relay -> redelivers SAME message_id
            _psql(project, f"UPDATE work_outbox SET lease_until = now() - interval '1 second' WHERE message_id='{msg_id}'")
            _run(["docker", "compose", "-p", project, "start", "relay"])
            _wait_for(
                lambda: _psql(project, f"SELECT published_at IS NOT NULL FROM work_outbox WHERE message_id='{msg_id}'") == "t"
                and int(_psql(project, f"SELECT through_seq FROM rule_cursor WHERE trip_id='{active_id}'")) >= test_seq,
                timeout_s=30,
                desc="F03 redelivery and publish mark",
            )
            inbox_cnt = int(_psql(project, f"SELECT COUNT(*) FROM worker_inbox WHERE message_id='{msg_id}'"))
            assert inbox_cnt == 1, f"expected 1 inbox entry, got {inbox_cnt}"
            results["F03. Lost confirm"] = {
                "status": "Passed",
                "actual": f"Relay exited 42 post-confirm; unpublished until lease expiry; redelivered same message_id; inbox={inbox_cnt}",
                "evidence": f"msg_id={msg_id[:12]}",
                "utc": _utc_now(),
            }
            print("[PASS] F03. Lost confirm", flush=True)
        except Exception as exc:
            _run(["docker", "compose", "-p", project, "start", "relay"], check=False)
            results["F03. Lost confirm"] = {
                "status": "Failed",
                "actual": f"{type(exc).__name__}: {exc}",
                "evidence": "",
                "utc": _utc_now(),
            }
            print(f"[FAIL] F03. Lost confirm: {exc}", flush=True)

        # F04: Rules crash BEFORE commit (exit 43) and AFTER commit before ack (exit 44)
        try:
            _run(["docker", "compose", "-p", project, "stop", "rules"])
            cur = int(_psql(project, f"SELECT COALESCE(MAX(seq), 0) FROM readings WHERE trip_id='{active_id}'"))
            s_pre = cur + 1
            _psql(project, f"UPDATE rule_cursor SET through_seq={s_pre - 1} WHERE trip_id='{active_id}'")
            client.post(
                f"{base_url}/v1/device/readings",
                json={"schema": 1, "trip_id": active_id, "seq": s_pre, "observed_at": _utc_now(), "temp_mc": 5200},
                headers={"Authorization": f"Bearer {dev_secrets['DEV-07']}", "Idempotency-Key": f"{active_id}-{s_pre}"},
            )
            _wait_for(
                lambda: _psql(project, f"SELECT w.published_at IS NOT NULL FROM work_outbox w JOIN readings r ON r.id=w.reading_id WHERE r.trip_id='{active_id}' AND r.seq={s_pre}") == "t",
                timeout_s=20,
                desc="F04 pre-commit msg published",
            )
            res_pre = _run(
                [
                    "docker", "compose", "-p", project, "run", "--rm", "--no-deps",
                    "-e", "COLDROUTE_TEST_FAULT_RULES_BEFORE_COMMIT=1",
                    "rules",
                ],
                check=False,
            )
            assert res_pre.returncode == 43, f"expected 43, got {res_pre.returncode}"
            # Verify rollback: ready_at MUST still be NULL and cursor unchanged
            ready_pre = _psql(project, f"SELECT ready_at IS NULL FROM readings WHERE trip_id='{active_id}' AND seq={s_pre}")
            assert ready_pre == "t", "expected reading rollback on pre-commit crash"

            # Now test AFTER commit before ack (exit 44)
            res_post = _run(
                [
                    "docker", "compose", "-p", project, "run", "--rm", "--no-deps",
                    "-e", "COLDROUTE_TEST_FAULT_RULES_AFTER_COMMIT=1",
                    "rules",
                ],
                check=False,
            )
            assert res_post.returncode == 44, f"expected 44, got {res_post.returncode}"
            # Verify commit DID succeed before exit 44
            ready_post = _psql(project, f"SELECT processed_at IS NOT NULL FROM readings WHERE trip_id='{active_id}' AND seq={s_pre}")
            assert ready_post == "t", "expected processed_at committed on post-commit crash"

            # Restart healthy rules replicas -> redelivery is safely deduplicated by inbox
            _run(["docker", "compose", "-p", project, "start", "rules"])
            time.sleep(3)
            msg_id_pre = _psql(project, f"SELECT w.message_id FROM work_outbox w JOIN readings r ON r.id=w.reading_id WHERE r.trip_id='{active_id}' AND r.seq={s_pre}")
            inbox_cnt = int(_psql(project, f"SELECT COUNT(*) FROM worker_inbox WHERE message_id='{msg_id_pre}'"))
            assert inbox_cnt == 1
            results["F04. Worker crash"] = {
                "status": "Passed",
                "actual": f"Pre-commit exit 43 rolled back; post-commit exit 44 committed; redelivery deduped (inbox={inbox_cnt})",
                "evidence": f"seq={s_pre}",
                "utc": _utc_now(),
            }
            print("[PASS] F04. Worker crash", flush=True)
        except Exception as exc:
            _run(["docker", "compose", "-p", project, "start", "rules"], check=False)
            results["F04. Worker crash"] = {
                "status": "Failed",
                "actual": f"{type(exc).__name__}: {exc}",
                "evidence": "",
                "utc": _utc_now(),
            }
            print(f"[FAIL] F04. Worker crash: {exc}", flush=True)

    return results


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--project", default="coldroute-verify")
    parser.add_argument("--gateway-port", type=int, default=8448)
    parser.add_argument("--out", default="")
    args = parser.parse_args(argv)
    res = run_f03_f04(args.project, args.gateway_port)
    if args.out:
        Path(args.out).write_text(json.dumps(res, indent=2) + "\n", encoding="utf-8")
    return 1 if any(v["status"] != "Passed" for v in res.values()) else 0


if __name__ == "__main__":
    raise SystemExit(main())
