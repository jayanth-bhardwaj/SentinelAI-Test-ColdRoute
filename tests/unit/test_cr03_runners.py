"""Regression tests for Batch CR-03 (Issues 17-20): load & soak runner validation."""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

import httpx
import pytest
from tests.drills import load_runner, soak_runner


def test_cr03_issue_19_manifest_validation_rejects_bad_inputs(tmp_path: Path):
    # Absent file
    with pytest.raises(ValueError):
        load_runner.load_and_validate_manifest(None, mode="baseline")
    with pytest.raises(ValueError):
        load_runner.load_and_validate_manifest(tmp_path / "missing.json", mode="baseline")

    # Empty list
    empty = tmp_path / "empty.json"
    empty.write_text("[]", encoding="utf-8")
    with pytest.raises(ValueError):
        load_runner.load_and_validate_manifest(empty, mode="baseline")

    # Duplicate trip_id
    dup = tmp_path / "dup.json"
    dup.write_text(
        json.dumps([{"trip_id": "t1", "device_token": "tok1"}, {"trip_id": "t1", "device_token": "tok2"}]),
        encoding="utf-8",
    )
    with pytest.raises(ValueError):
        load_runner.load_and_validate_manifest(dup, mode="baseline", allow_custom_count=True)

    # Wrong count for baseline (needs 12)
    short = tmp_path / "short.json"
    short.write_text(json.dumps([{"trip_id": "t1", "device_token": "tok1"}]), encoding="utf-8")
    with pytest.raises(ValueError):
        load_runner.load_and_validate_manifest(short, mode="baseline")

    # CLI exits nonzero without manifest
    assert load_runner.main(["--enable-load", "--mode", "baseline"]) != 0


def test_cr03_issue_20_criteria_reject_duplicates_and_slow_p95():
    ok, failures = load_runner.evaluate_criteria(
        mode="baseline",
        send_summary={"expected_new": 10, "accepted": 9, "duplicates": 1, "errors": 0, "p95_ms": 350.0},
        db_summary={"committed": 9, "processed": 9, "p95_process_ms": 6000.0, "drain_s": 1.0},
    )
    assert not ok
    assert any("accepted" in f for f in failures)
    assert any("duplicates" in f for f in failures)
    assert any("intake_p95_ms" in f for f in failures)
    assert any("process_p95_ms" in f for f in failures)

    ok_burst, burst_failures = load_runner.evaluate_criteria(
        mode="burst",
        send_summary={"expected_new": 10, "accepted": 10, "duplicates": 0, "errors": 0, "p95_ms": 100.0},
        db_summary={"committed": 10, "processed": 10, "p95_process_ms": 200.0, "drain_s": 125.0},
    )
    assert not ok_burst
    assert any("burst_drain_s" in f for f in burst_failures)


def test_cr03_issue_17_soak_runner_executes_and_fails_incomplete(tmp_path: Path, monkeypatch):
    ledger = tmp_path / "soak.sqlite3"
    # Init-only must leave all slots pending and summarize as NOT passed
    soak_runner.init_ledger(
        ledger,
        dt.datetime(2026, 6, 1, 0, 0, 0, tzinfo=dt.UTC),
        device_count=2,
        ticks_per_device=2,
        tick_interval_s=0.05,
        probe_windows=1,
        probe_interval_s=0.05,
    )
    summary = soak_runner.summarize_ledger(ledger)
    assert summary["all_slots_sent"] is False
    assert summary["all_probes_ok"] is False

    # Confirm without manifest/password exits nonzero instead of faking success
    assert soak_runner.main(["--confirm-24h-run", "--ledger", str(ledger)]) != 0

    # Mock HTTP transport and execute a tiny 2x2 soak run end-to-end
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/device/readings":
            return httpx.Response(201, json={"receipt_id": "rcpt-1", "seq": 1, "status": "accepted", "trace_id": "0" * 32})
        if req.url.path == "/v1/auth/login":
            return httpx.Response(200, json={"csrf_token": "csrf"})
        if req.url.path == "/v1/trips":
            return httpx.Response(200, json={"items": []})
        if req.url.path == "/ready":
            return httpx.Response(200, json={"status": "ready"})
        if req.url.path == "/v1/auth/logout":
            return httpx.Response(204)
        return httpx.Response(404)

    orig_client = soak_runner.httpx.Client
    monkeypatch.setattr(
        soak_runner.httpx,
        "Client",
        lambda **kw: orig_client(transport=httpx.MockTransport(handler)),
    )
    passed, report = soak_runner.execute_soak(
        ledger_path=tmp_path / "run.sqlite3",
        base_url="https://stub.invalid",
        ca_file="unused",
        pairs=[("t1", "tok1"), ("t2", "tok2")],
        probe_login="n1",
        probe_password="pw",
        ticks_per_device=2,
        tick_interval_s=0.01,
        probe_windows=2,
        probe_interval_s=0.01,
        project="coldroute-verify",
        reconcile_db=False,
        drain_window_s=1.0,
        enable_faults=False,
    )
    assert passed is True
    assert report["ledger"]["slots"]["sent"] == 4
    assert report["ledger"]["probes"]["ok"] == 2
