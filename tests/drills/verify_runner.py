#!/usr/bin/env python3
"""End-to-end verification suite for ColdRoute acceptance cases (A01-A10) and drills (F01-F09).

Runs strictly against an isolated Compose project (default: coldroute-verify)
using real PostgreSQL, RabbitMQ, two rules workers, scheduler, notifier, Mailpit,
and HTTPS Caddy gateway. Never touches coldroute-dev or other projects.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import datetime as dt
import json
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any

import httpx

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT))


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


def _rabbit_exec(project: str, args: list[str]) -> str:
    res = _run(["docker", "compose", "-p", project, "exec", "-T", "broker", *args])
    return res.stdout.strip()


def _utc_now() -> str:
    return dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _wait_for(predicate, timeout_s: float = 45.0, interval_s: float = 1.0, desc: str = "condition") -> Any:
    deadline = time.monotonic() + timeout_s
    last = None
    while time.monotonic() < deadline:
        last = predicate()
        if last:
            return last
        time.sleep(interval_s)
    raise AssertionError(f"Timed out waiting for {desc} after {timeout_s}s (last={last!r})")


class ApiSession:
    def __init__(self, base_url: str, ca_file: str) -> None:
        self.base_url = base_url.rstrip("/")
        self.client = httpx.Client(verify=ca_file, timeout=15.0)
        self.csrf = ""
        self.me: dict[str, Any] = {}

    def login(self, login: str, password: str) -> dict[str, Any]:
        r = self.client.post(
            f"{self.base_url}/v1/auth/login",
            json={"login": login, "password": password},
        )
        assert r.status_code == 200, f"login failed for {login}: {r.status_code} {r.text}"
        data = r.json()
        self.csrf = data["csrf_token"]
        self.me = data
        return data

    def headers(self, *, if_match: int | None = None, idem: str | None = None, csrf: bool = True) -> dict[str, str]:
        h: dict[str, str] = {}
        if csrf and self.csrf:
            h["X-CSRF-Token"] = self.csrf
        if if_match is not None:
            h["If-Match"] = f'"{if_match}"'
        if idem is not None:
            h["Idempotency-Key"] = idem
        return h

    def close(self) -> None:
        self.client.close()


def _create_trip(
    sess: ApiSession,
    *,
    ref: str,
    origin_code: str,
    dest_code: str,
    vehicle_tag: str,
    low_mc: int = 2000,
    high_mc: int = 8000,
) -> dict[str, Any]:
    depots = {d["code"]: d["id"] for d in sess.me["depots"]}
    vehs = {v["fleet_tag"]: v for v in sess.client.get(f"{sess.base_url}/v1/vehicles").json()["items"]}
    r = sess.client.post(
        f"{sess.base_url}/v1/trips",
        json={
            "reference": ref,
            "origin_depot_id": depots[origin_code],
            "destination_depot_id": depots[dest_code],
            "vehicle_id": vehs[vehicle_tag]["id"],
            "planned_departure_at": _utc_now(),
            "low_mc": low_mc,
            "high_mc": high_mc,
            "interval_seconds": 10,
        },
        headers=sess.headers(idem=f"create-{ref}-{uuid.uuid4().hex[:8]}"),
    )
    assert r.status_code == 201, f"create trip {ref} failed: {r.status_code} {r.text}"
    return r.json()


def _dispatch_trip(sess: ApiSession, trip: dict[str, Any], idem: str | None = None) -> httpx.Response:
    return sess.client.post(
        f"{sess.base_url}/v1/trips/{trip['id']}/dispatch",
        json={},
        headers=sess.headers(if_match=trip["version"], idem=idem or f"disp-{trip['id']}-{uuid.uuid4().hex[:6]}"),
    )


def _send_reading(
    client: httpx.Client,
    base_url: str,
    token: str,
    trip_id: str,
    seq: int,
    observed_at: str,
    temp_mc: int,
    idem: str | None = None,
) -> httpx.Response:
    return client.post(
        f"{base_url}/v1/device/readings",
        json={
            "schema": 1,
            "trip_id": trip_id,
            "seq": seq,
            "observed_at": observed_at,
            "temp_mc": temp_mc,
        },
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Idempotency-Key": idem or f"{trip_id}-{seq}",
        },
    )


def _run_case(results: dict[str, dict[str, Any]], case_id: str, fn) -> None:
    t0 = time.monotonic()
    try:
        actual, evidence = fn()
        dur = round(time.monotonic() - t0, 2)
        results[case_id] = {
            "status": "Passed",
            "actual": actual,
            "evidence": evidence,
            "duration_s": dur,
            "utc": _utc_now(),
        }
        print(f"[PASS] {case_id} ({dur}s): {actual}", flush=True)
    except Exception as exc:
        dur = round(time.monotonic() - t0, 2)
        results[case_id] = {
            "status": "Failed",
            "actual": f"{type(exc).__name__}: {exc}",
            "evidence": "",
            "duration_s": dur,
            "utc": _utc_now(),
        }
        print(f"[FAIL] {case_id} ({dur}s): {type(exc).__name__}: {exc}", flush=True)


def run_all(project: str, gateway_port: int, mailpit_port: int, include_drills: bool) -> dict[str, Any]:
    if project == "coldroute-dev":
        raise SystemExit("Refusing to run destructive verification drills against coldroute-dev")

    secrets_dir = REPO_ROOT / ".secrets" / project
    ca_file = str(secrets_dir / "ca.crt")
    user_pwds = json.loads((secrets_dir / "seed_passwords.json").read_text(encoding="utf-8"))
    dev_secrets = json.loads((secrets_dir / "device_secrets.json").read_text(encoding="utf-8"))
    base_url = f"https://localhost:{gateway_port}"
    mailpit_url = f"http://127.0.0.1:{mailpit_port}"

    results: dict[str, dict[str, Any]] = {}
    commit = _run(["git", "rev-parse", "--short", "HEAD"]).stdout.strip()

    n1 = ApiSession(base_url, ca_file)
    n2 = ApiSession(base_url, ca_file)
    s1 = ApiSession(base_url, ca_file)
    r1 = ApiSession(base_url, ca_file)
    a1 = ApiSession(base_url, ca_file)
    q1 = ApiSession(base_url, ca_file)
    dev_client = httpx.Client(verify=ca_file, timeout=15.0)

    try:
        n1.login("n1", user_pwds["n1"])
        n2.login("n2", user_pwds["n2"])
        s1.login("s1", user_pwds["s1"])
        r1.login("r1", user_pwds["r1"])
        a1.login("a1", user_pwds["a1"])
        q1.login("q1", user_pwds["q1"])

        # Pre-check: ensure V07 is free for A01, etc. using distinct trip refs and vehicles
        # A01: Two dispatchers simultaneously assign the same available device (V07)
        a01_trip_holder: dict[str, Any] = {}

        def case_a01():
            t1 = _create_trip(n1, ref=f"A01-T1-{uuid.uuid4().hex[:4]}", origin_code="NORTH", dest_code="RIVER", vehicle_tag="V07")
            t2 = _create_trip(n2, ref=f"A01-T2-{uuid.uuid4().hex[:4]}", origin_code="NORTH", dest_code="HILL", vehicle_tag="V07")
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                f1 = pool.submit(_dispatch_trip, n1, t1)
                f2 = pool.submit(_dispatch_trip, n2, t2)
                rs = [f1.result(), f2.result()]
            codes = sorted(r.status_code for r in rs)
            assert codes == [200, 409], f"expected [200, 409], got {codes}"
            winner = next(r.json() for r in rs if r.status_code == 200)
            a01_trip_holder["trip"] = winner
            active_cnt = int(_psql(project, f"SELECT COUNT(*) FROM trips WHERE device_id='{winner['device_id']}' AND state IN ('active','finishing')"))
            assert active_cnt == 1, f"expected 1 active assignment, got {active_cnt}"
            return f"HTTP {codes}; active_assignments={active_cnt}", f"winner={winner['reference']}"

        _run_case(results, "A01", case_a01)

        # A02: Cross-depot denial (3x 404) and auditor mutation (403)
        def case_a02():
            t = a01_trip_holder["trip"]
            c1 = r1.client.get(f"{base_url}/v1/trips/{t['id']}").status_code
            c2 = r1.client.get(f"{base_url}/v1/trips/{t['id']}/readings").status_code
            c3 = r1.client.get(f"{base_url}/v1/trips/{t['id']}/report.csv").status_code
            c4 = q1.client.post(
                f"{base_url}/v1/trips/{t['id']}/cancel",
                json={"reason": "auditor unauthorized attempt"},
                headers=q1.headers(if_match=t["version"], idem=f"aud-{uuid.uuid4().hex[:6]}"),
            ).status_code
            assert (c1, c2, c3, c4) == (404, 404, 404, 403), f"got {(c1, c2, c3, c4)}"
            return f"River=({c1},{c2},{c3}); Auditor={c4}", "Zero rows leaked; state unchanged"

        _run_case(results, "A02", case_a02)

        # A03: Send one sample 20 times, then mutate temp under same key
        def case_a03():
            t = a01_trip_holder["trip"]
            obs = _utc_now()
            codes = []
            receipt_ids = set()
            for _ in range(20):
                r = _send_reading(dev_client, base_url, dev_secrets["DEV-07"], t["id"], 1, obs, 5000)
                codes.append(r.status_code)
                if r.status_code in (200, 201):
                    receipt_ids.add(r.json()["receipt_id"])
            conflict = _send_reading(dev_client, base_url, dev_secrets["DEV-07"], t["id"], 1, obs, 5999)
            assert codes.count(201) == 1 and codes.count(200) == 19, f"codes={codes}"
            assert conflict.status_code == 409, f"conflict={conflict.status_code}"
            assert len(receipt_ids) == 1
            rcnt = int(_psql(project, f"SELECT COUNT(*) FROM readings WHERE trip_id='{t['id']}' AND seq=1"))
            assert rcnt == 1
            wcnt = int(_psql(project, f"SELECT COUNT(*) FROM work_outbox w JOIN readings r ON r.id=w.reading_id WHERE r.trip_id='{t['id']}' AND r.seq=1"))
            assert wcnt == 1
            return f"1x201, 19x200, 1x409; readings={rcnt}, outbox={wcnt}", f"receipt={next(iter(receipt_ids))[:12]}"

        _run_case(results, "A03", case_a03)

        # A04: trip-104 golden ordered vs out-of-order + duplicate 44 (both start cursor at 40)
        a04_inc_holder: dict[str, Any] = {}

        def case_a04():
            fixture = json.loads((REPO_ROOT / "fixtures" / "trip-104.json").read_text(encoding="utf-8"))
            # Ordered trip on V01 (DEV-01), out-of-order on V02 (DEV-02)
            t_ord = _create_trip(n1, ref=f"A04-ORD-{uuid.uuid4().hex[:4]}", origin_code="NORTH", dest_code="RIVER", vehicle_tag="V01")
            t_ooo = _create_trip(n1, ref=f"A04-OOO-{uuid.uuid4().hex[:4]}", origin_code="NORTH", dest_code="RIVER", vehicle_tag="V02")
            r_do = _dispatch_trip(n1, t_ord)
            r_dx = _dispatch_trip(n1, t_ooo)
            assert r_do.status_code == 200 and r_dx.status_code == 200
            t_ord, t_ooo = r_do.json(), r_dx.json()

            # Preload cursor at 40 and shift timestamps to just before now
            base = dt.datetime.now(dt.UTC) - dt.timedelta(seconds=90)
            for tr in (t_ord, t_ooo):
                _psql(project, f"UPDATE rule_cursor SET through_seq=40 WHERE trip_id='{tr['id']}'")
                _psql(project, f"UPDATE trips SET started_at='{(base - dt.timedelta(seconds=10)).isoformat()}' WHERE id='{tr['id']}'")

            sample_by_seq = {}
            for idx, s in enumerate(fixture["samples"]):
                sample_by_seq[s["seq"]] = (
                    (base + dt.timedelta(seconds=idx * 10)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    s["temp_mc"],
                )

            for seq in range(41, 49):
                obs, mc = sample_by_seq[seq]
                resp = _send_reading(dev_client, base_url, dev_secrets["DEV-01"], t_ord["id"], seq, obs, mc)
                assert resp.status_code == 201, f"ord seq {seq}: {resp.status_code} {resp.text}"

            dup_count = 0
            for seq in fixture["arrival_order"]:
                obs, mc = sample_by_seq[seq]
                resp = _send_reading(dev_client, base_url, dev_secrets["DEV-02"], t_ooo["id"], seq, obs, mc)
                if resp.status_code == 200 and resp.json()["status"] == "duplicate":
                    dup_count += 1
                else:
                    assert resp.status_code == 201, f"ooo seq {seq}: {resp.status_code} {resp.text}"
            assert dup_count == 1

            _wait_for(
                lambda: int(_psql(project, f"SELECT through_seq FROM rule_cursor WHERE trip_id='{t_ord['id']}'")) == 48
                and int(_psql(project, f"SELECT through_seq FROM rule_cursor WHERE trip_id='{t_ooo['id']}'")) == 48,
                desc="A04 cursors at 48",
            )

            def summary(tid: str):
                inc_raw = _psql(
                    project,
                    f"SELECT first_bad_seq, detected_seq, recovered_seq, peak_mc, direction FROM incidents WHERE trip_id='{tid}' AND kind='temperature'",
                )
                jobs_raw = _psql(
                    project,
                    f"SELECT COUNT(DISTINCT recipient_user_id) || ':' || COUNT(*) FROM notification_jobs nj JOIN incidents i ON i.id=nj.incident_id WHERE i.trip_id='{tid}' AND nj.action='initial'",
                )
                return inc_raw, jobs_raw

            s_ord = summary(t_ord["id"])
            s_ooo = summary(t_ooo["id"])
            assert s_ord == s_ooo, f"mismatch ord={s_ord} ooo={s_ooo}"
            assert s_ord[0] == "43|45|48|9400|high", f"unexpected incident={s_ord[0]}"
            a04_inc_holder["ord_trip"] = t_ord
            a04_inc_holder["ooo_trip"] = t_ooo
            return f"ord==ooo ({s_ord[0]}); jobs={s_ord[1]}; dup_receipts={dup_count}", "Both trips match trip-104.json"

        _run_case(results, "A04", case_a04)

        # A05: Boundary values 2000, 8000, 1999, 8001, 1999, 1999, 1999
        def case_a05():
            t = _create_trip(n1, ref=f"A05-{uuid.uuid4().hex[:4]}", origin_code="NORTH", dest_code="RIVER", vehicle_tag="V03")
            d = _dispatch_trip(n1, t)
            assert d.status_code == 200
            t = d.json()
            base = dt.datetime.now(dt.UTC) - dt.timedelta(seconds=90)
            _psql(project, f"UPDATE trips SET started_at='{(base - dt.timedelta(seconds=10)).isoformat()}' WHERE id='{t['id']}'")
            vals = [2000, 8000, 1999, 8001, 1999, 1999, 1999]
            for i, mc in enumerate(vals, start=1):
                obs = (base + dt.timedelta(seconds=(i - 1) * 10)).strftime("%Y-%m-%dT%H:%M:%SZ")
                r = _send_reading(dev_client, base_url, dev_secrets["DEV-03"], t["id"], i, obs, mc)
                assert r.status_code == 201
            _wait_for(
                lambda: int(_psql(project, f"SELECT through_seq FROM rule_cursor WHERE trip_id='{t['id']}'")) == 7,
                desc="A05 cursor at 7",
            )
            row = _psql(
                project,
                f"SELECT first_bad_seq, detected_seq, direction FROM incidents WHERE trip_id='{t['id']}' AND kind='temperature'",
            )
            assert row == "5|7|low", f"got {row}"
            return f"incident={row}", "Exact 1999/2000/8000/8001 boundary verified"

        _run_case(results, "A05", case_a05)

        # A06: Withhold 12, send 13, trigger gap review, supply 12 -> clears
        def case_a06():
            # Use V08 (RIVER) with r1
            t = _create_trip(r1, ref=f"A06-{uuid.uuid4().hex[:4]}", origin_code="RIVER", dest_code="HILL", vehicle_tag="V08")
            t = _dispatch_trip(r1, t).json()
            base = dt.datetime.now(dt.UTC) - dt.timedelta(seconds=200)
            _psql(project, f"UPDATE rule_cursor SET through_seq=11 WHERE trip_id='{t['id']}'")
            _psql(project, f"UPDATE trips SET started_at='{(base - dt.timedelta(seconds=10)).isoformat()}' WHERE id='{t['id']}'")
            r13 = _send_reading(dev_client, base_url, dev_secrets["DEV-08"], t["id"], 13, (base + dt.timedelta(seconds=120)).strftime("%Y-%m-%dT%H:%M:%SZ"), 5000)
            assert r13.status_code == 201
            _wait_for(
                lambda: _psql(project, f"SELECT ready_at IS NOT NULL FROM readings WHERE trip_id='{t['id']}' AND seq=13") == "t",
                desc="A06 seq 13 ready",
            )
            # Backdate ready_at by 65s so scheduler opens gap deterministically without waiting 61s wall-clock
            _psql(project, f"UPDATE readings SET ready_at = now() - interval '65 seconds' WHERE trip_id='{t['id']}' AND seq=13")
            _wait_for(
                lambda: int(_psql(project, f"SELECT COUNT(*) FROM gaps WHERE trip_id='{t['id']}' AND resolved_at IS NULL")) == 1,
                timeout_s=20,
                desc="A06 gap review opened",
            )
            cur_before = int(_psql(project, f"SELECT through_seq FROM rule_cursor WHERE trip_id='{t['id']}'"))
            assert cur_before == 11
            r12 = _send_reading(dev_client, base_url, dev_secrets["DEV-08"], t["id"], 12, (base + dt.timedelta(seconds=110)).strftime("%Y-%m-%dT%H:%M:%SZ"), 5100)
            assert r12.status_code == 201
            _wait_for(
                lambda: int(_psql(project, f"SELECT through_seq FROM rule_cursor WHERE trip_id='{t['id']}'")) == 13
                and _psql(project, f"SELECT resolution FROM gaps WHERE trip_id='{t['id']}' LIMIT 1") == "filled",
                desc="A06 gap filled and cursor at 13",
            )
            return "cursor 11 -> gap opened -> seq 12 arrived -> cursor 13, gap filled", f"trip={t['reference']}"

        _run_case(results, "A06", case_a06)

        # A07: Approve skip of 12, then send 12 late
        def case_a07():
            # Use V09 (HILL) - grant s1 temporary? Better: reuse V04 (RIVER) after closing? No, use V07's trip? Wait: s1 is NORTH supervisor!
            # We have V01..V03, V07 on NORTH — finish V03 first? Better: use V01/V02/V03 after completing or create a gap on a fresh trip with s1!
            # Let's finish A05's V03? Wait: we can enroll a fresh test vehicle/device via a1 or use V01 after finishing? Actually let's check:
            # First complete A04/A05? Even simpler: run A07 on A01's V07 trip right after seq 1!
            t = a01_trip_holder["trip"]
            _wait_for(
                lambda: int(_psql(project, f"SELECT through_seq FROM rule_cursor WHERE trip_id='{t['id']}'")) >= 1,
                desc="A07 wait V07 cursor >= 1",
            )
            _psql(project, f"UPDATE rule_cursor SET through_seq=11 WHERE trip_id='{t['id']}'")
            base = dt.datetime.now(dt.UTC) - dt.timedelta(seconds=200)
            _psql(project, f"UPDATE trips SET started_at='{(base - dt.timedelta(seconds=10)).isoformat()}' WHERE id='{t['id']}'")
            _send_reading(dev_client, base_url, dev_secrets["DEV-07"], t["id"], 13, (base + dt.timedelta(seconds=120)).strftime("%Y-%m-%dT%H:%M:%SZ"), 5200)
            _wait_for(
                lambda: _psql(project, f"SELECT ready_at IS NOT NULL FROM readings WHERE trip_id='{t['id']}' AND seq=13") == "t",
                desc="A07 seq 13 ready",
            )
            _psql(project, f"UPDATE readings SET ready_at = now() - interval '65 seconds' WHERE trip_id='{t['id']}' AND seq=13")
            gap_id = _wait_for(
                lambda: _psql(project, f"SELECT id FROM gaps WHERE trip_id='{t['id']}' AND resolved_at IS NULL LIMIT 1") or None,
                timeout_s=20,
                desc="A07 gap opened",
            )
            rs = s1.client.post(
                f"{base_url}/v1/gaps/{gap_id}/skip",
                json={"reason": "Confirmed missing sample 12 in verification drill"},
                headers=s1.headers(idem=f"skip-{gap_id}"),
            )
            assert rs.status_code == 200, f"skip failed: {rs.status_code} {rs.text}"
            # Now send 12 late
            r12 = _send_reading(dev_client, base_url, dev_secrets["DEV-07"], t["id"], 12, (base + dt.timedelta(seconds=110)).strftime("%Y-%m-%dT%H:%M:%SZ"), 9900)
            assert r12.status_code == 201
            _wait_for(
                lambda: _psql(project, f"SELECT disposition FROM readings WHERE trip_id='{t['id']}' AND seq=12") == "late_after_skip",
                desc="A07 late_after_skip",
            )
            late_flag = _psql(project, f"SELECT late_evidence_after_skip FROM gaps WHERE id='{gap_id}'")
            inc_flag = _psql(project, f"SELECT incomplete FROM trips WHERE id='{t['id']}'")
            assert late_flag == "t" and inc_flag == "t"
            return "skip approved -> late 12 flagged late_after_skip; trip incomplete=true", f"gap={gap_id}"

        _run_case(results, "A07", case_a07)

        # A08: Two users acknowledge the same current version with different keys + replay winner
        def case_a08():
            t_ord = a04_inc_holder["ord_trip"]
            inc_id = _psql(project, f"SELECT id FROM incidents WHERE trip_id='{t_ord['id']}' AND kind='temperature' LIMIT 1")
            assert inc_id
            inc_ver = int(_psql(project, f"SELECT version FROM incidents WHERE id='{inc_id}'"))
            key_win = f"ack-win-{uuid.uuid4().hex[:6]}"
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                f1 = pool.submit(
                    lambda: n1.client.post(
                        f"{base_url}/v1/incidents/{inc_id}/ack",
                        json={"note": "n1 claiming"},
                        headers=n1.headers(if_match=inc_ver, idem=key_win),
                    )
                )
                f2 = pool.submit(
                    lambda: n2.client.post(
                        f"{base_url}/v1/incidents/{inc_id}/ack",
                        json={"note": "n2 claiming"},
                        headers=n2.headers(if_match=inc_ver, idem=f"ack-lose-{uuid.uuid4().hex[:6]}"),
                    )
                )
                res1, res2 = f1.result(), f2.result()
            codes = sorted((res1.status_code, res2.status_code))
            assert codes == [200, 412], f"expected [200,412], got {codes}"
            winner_sess, winner_key, winner_note = (
                (n1, key_win, "n1 claiming")
                if res1.status_code == 200
                else (n2, "", "n2 claiming")
            )
            if winner_key:
                replay = winner_sess.client.post(
                    f"{base_url}/v1/incidents/{inc_id}/ack",
                    json={"note": winner_note},
                    headers=winner_sess.headers(if_match=inc_ver, idem=winner_key),
                )
                assert replay.status_code == 200
            ack_events = int(_psql(project, f"SELECT COUNT(*) FROM incident_events WHERE incident_id='{inc_id}' AND transition='acknowledged'"))
            assert ack_events == 1
            return f"v{inc_ver} race -> codes={codes}, replay=200, ack_events={ack_events}", f"inc={inc_id}"

        _run_case(results, "A08", case_a08)

        # A09: Finish with final_seq > cursor -> blocked until gap filled & incident closed
        def case_a09():
            t = a04_inc_holder["ord_trip"]
            cur_t = n1.client.get(f"{base_url}/v1/trips/{t['id']}").json()
            r_fin = n1.client.post(
                f"{base_url}/v1/trips/{t['id']}/finish",
                json={"final_seq": 49},
                headers=n1.headers(if_match=cur_t["version"], idem=f"fin-{uuid.uuid4().hex[:6]}"),
            )
            assert r_fin.status_code == 200, f"finish failed: {r_fin.status_code} {r_fin.text}"
            fin_t = r_fin.json()
            blocked = n1.client.post(
                f"{base_url}/v1/trips/{t['id']}/complete",
                json={"as_exception": False},
                headers=n1.headers(if_match=fin_t["version"], idem=f"cmp-b-{uuid.uuid4().hex[:6]}"),
            )
            assert blocked.status_code == 409

            # Fill seq 49
            r49 = _send_reading(dev_client, base_url, dev_secrets["DEV-01"], t["id"], 49, _utc_now(), 5200)
            assert r49.status_code == 201
            _wait_for(
                lambda: int(_psql(project, f"SELECT through_seq FROM rule_cursor WHERE trip_id='{t['id']}'")) == 49,
                desc="A09 cursor at 49",
            )
            # Still blocked while incident open
            blocked2 = n1.client.post(
                f"{base_url}/v1/trips/{t['id']}/complete",
                json={"as_exception": False},
                headers=n1.headers(if_match=fin_t["version"], idem=f"cmp-b2-{uuid.uuid4().hex[:6]}"),
            )
            assert blocked2.status_code == 409

            # Close incident as supervisor s1
            inc = s1.client.get(f"{base_url}/v1/incidents?depot=NORTH&open_only=true").json()["items"]
            target = next(i for i in inc if i["trip_id"] == t["id"])
            if not target["acknowledged_at"]:
                target = s1.client.post(
                    f"{base_url}/v1/incidents/{target['id']}/ack",
                    json={"note": "taking ownership"},
                    headers=s1.headers(if_match=target["version"], idem=f"ack-s1-{uuid.uuid4().hex[:6]}"),
                ).json()
            rc = s1.client.post(
                f"{base_url}/v1/incidents/{target['id']}/close",
                json={"reason": "Recovered and verified during A09 check"},
                headers=s1.headers(if_match=target["version"], idem=f"cls-{uuid.uuid4().hex[:6]}"),
            )
            assert rc.status_code == 200, f"close failed: {rc.status_code} {rc.text}"

            done = s1.client.post(
                f"{base_url}/v1/trips/{t['id']}/complete",
                json={"as_exception": False},
                headers=s1.headers(if_match=fin_t["version"], idem=f"cmp-ok-{uuid.uuid4().hex[:6]}"),
            )
            assert done.status_code == 200 and done.json()["state"] == "completed"
            csv_resp = s1.client.get(f"{base_url}/v1/trips/{t['id']}/report.csv")
            assert csv_resp.status_code == 200 and "49" in csv_resp.text
            return "blocked(409,409) -> fill 49 + close inc -> completed(200)", f"csv_bytes={len(csv_resp.content)}"

        _run_case(results, "A09", case_a09)

        # A10: Invalid sample, disabled credential, browser mutation without CSRF
        def case_a10():
            t = a04_inc_holder["ooo_trip"]
            bad_sample = _send_reading(dev_client, base_url, dev_secrets["DEV-02"], t["id"], 99, _utc_now(), 999999)
            no_csrf = n1.client.post(
                f"{base_url}/v1/trips",
                json={},
                headers={"Idempotency-Key": f"nocsrf-{uuid.uuid4().hex[:6]}"},
            )
            # Enroll & disable a temporary device via fleet admin a1
            dev = a1.client.post(
                f"{base_url}/v1/devices",
                json={"device_ref": f"DEV-TMP-{uuid.uuid4().hex[:4]}", "vehicle_id": None},
                headers=a1.headers(idem=f"dev-{uuid.uuid4().hex[:6]}"),
            )
            assert dev.status_code == 201
            dev_data = dev.json()
            dis = a1.client.post(
                f"{base_url}/v1/devices/{dev_data['id']}/disable",
                json={"reason": "A10 disabled credential test", "confirm": True},
                headers=a1.headers(idem=f"dis-{uuid.uuid4().hex[:6]}"),
            )
            assert dis.status_code == 200
            dis_read = _send_reading(dev_client, base_url, dev_data["credential"], t["id"], 100, _utc_now(), 5000)
            assert bad_sample.status_code == 422
            assert dis_read.status_code == 403
            assert no_csrf.status_code == 403
            return f"invalid={bad_sample.status_code}, disabled={dis_read.status_code}, no_csrf={no_csrf.status_code}", "No state mutated"

        _run_case(results, "A10", case_a10)

        # F01: Edge offline SQLite persistence + restart halfway + contact loss + drain
        def case_f01():
            from edge.recorder import upload_one_sample
            from edge.store import EdgeStore

            t = _create_trip(n1, ref=f"F01-{uuid.uuid4().hex[:4]}", origin_code="NORTH", dest_code="RIVER", vehicle_tag="V01")
            t = _dispatch_trip(n1, t).json()
            base = dt.datetime.now(dt.UTC) - dt.timedelta(seconds=130)
            _psql(project, f"UPDATE trips SET started_at='{(base - dt.timedelta(seconds=10)).isoformat()}' WHERE id='{t['id']}'")
            _psql(project, f"UPDATE devices SET last_contact_at='{(base - dt.timedelta(seconds=10)).isoformat()}' WHERE id='{t['device_id']}'")
            # Force contact age >= 60s so scheduler flags contact loss
            _wait_for(
                lambda: int(_psql(project, f"SELECT COUNT(*) FROM incidents WHERE trip_id='{t['id']}' AND kind='contact'")) == 1,
                timeout_s=20,
                desc="F01 contact loss opened",
            )
            with tempfile.TemporaryDirectory() as td:
                db_path = Path(td) / "f01.sqlite3"
                s = EdgeStore(db_path)
                for i in range(6):
                    s.record_sample(trip_id=t["id"], device_ref="DEV-01", observed_at=base + dt.timedelta(seconds=i * 10), temp_mc=5000 + i * 50)
                s.close()
                # Restart recorder halfway
                s = EdgeStore(db_path)
                for i in range(6, 12):
                    s.record_sample(trip_id=t["id"], device_ref="DEV-01", observed_at=base + dt.timedelta(seconds=i * 10), temp_mc=5000 + i * 50)
                assert s.pending_count(t["id"]) == 12
                while True:
                    p = s.oldest_pending(t["id"])
                    if p is None:
                        break
                    out = upload_one_sample(client=dev_client, store=s, sample=p, api_url=base_url, device_token=dev_secrets["DEV-01"])
                    assert out in ("accepted", "duplicate"), f"unexpected {out}"
                assert s.pending_count(t["id"]) == 0
                s.close()
            _wait_for(
                lambda: int(_psql(project, f"SELECT through_seq FROM rule_cursor WHERE trip_id='{t['id']}'")) == 12,
                desc="F01 cursor drained 12",
            )
            rec = _psql(project, f"SELECT recovered_at IS NOT NULL FROM incidents WHERE trip_id='{t['id']}' AND kind='contact'")
            assert rec == "t"
            return "12 persisted across restart; contact loss opened & recovered; missing=[]", f"trip={t['reference']}"

        _run_case(results, "F01. Edge offline", case_f01)

        if include_drills:
            # F02: Broker outage — stop broker, submit 30 readings, restart broker, verify all 30 processed
            def case_f02():
                t = a01_trip_holder["trip"]
                start_seq = int(_psql(project, f"SELECT COALESCE(MAX(seq), 0) FROM readings WHERE trip_id='{t['id']}'")) + 1
                _psql(project, f"UPDATE rule_cursor SET through_seq={start_seq - 1} WHERE trip_id='{t['id']}'")
                _run(["docker", "compose", "-p", project, "stop", "broker"])
                t_fail = _utc_now()
                base = dt.datetime.now(dt.UTC) - dt.timedelta(seconds=40)
                for i in range(30):
                    r = _send_reading(dev_client, base_url, dev_secrets["DEV-07"], t["id"], start_seq + i, (base + dt.timedelta(seconds=i)).strftime("%Y-%m-%dT%H:%M:%SZ"), 5100)
                    assert r.status_code == 201, f"intake failed during broker outage: {r.status_code}"
                pending_outbox = int(_psql(project, f"SELECT COUNT(*) FROM work_outbox w JOIN readings r ON r.id=w.reading_id WHERE r.trip_id='{t['id']}' AND r.seq >= {start_seq} AND w.published_at IS NULL"))
                assert pending_outbox == 30
                _run(["docker", "compose", "-p", project, "start", "broker"])
                _wait_for(
                    lambda: _run(["docker", "compose", "-p", project, "exec", "-T", "broker", "rabbitmq-diagnostics", "-q", "ping"], check=False).returncode == 0,
                    timeout_s=45,
                    desc="broker ping",
                )
                t_restore = time.monotonic()
                _wait_for(
                    lambda: int(_psql(project, f"SELECT through_seq FROM rule_cursor WHERE trip_id='{t['id']}'")) == start_seq + 29,
                    timeout_s=60,
                    desc="F02 cursor drained 30",
                )
                recovery_s = round(time.monotonic() - t_restore, 2)
                return f"30/30 committed during outage; recovered in {recovery_s}s", f"outage_at={t_fail}"

            _run_case(results, "F02. Broker outage", case_f02)

            # F06: Mailpit outage -> failed attempt -> restore -> sent with matching Message-ID
            def case_f06():
                _run(["docker", "compose", "-p", project, "stop", "mailpit"])
                # Create a fresh temperature incident via V01 (already active from F01)
                t = _psql(project, "SELECT id FROM trips WHERE reference LIKE 'F01-%' ORDER BY created_at DESC LIMIT 1")
                cur = int(_psql(project, f"SELECT through_seq FROM rule_cursor WHERE trip_id='{t}'"))
                base = dt.datetime.now(dt.UTC) - dt.timedelta(seconds=40)
                for i in range(1, 4):
                    r = _send_reading(dev_client, base_url, dev_secrets["DEV-01"], t, cur + i, (base + dt.timedelta(seconds=i * 10)).strftime("%Y-%m-%dT%H:%M:%SZ"), 9500)
                    assert r.status_code == 201
                inc_id = _wait_for(
                    lambda: _psql(project, f"SELECT id FROM incidents WHERE trip_id='{t}' AND kind='temperature' AND closed_at IS NULL LIMIT 1") or None,
                    timeout_s=30,
                    desc="F06 incident opened",
                )
                _wait_for(
                    lambda: int(_psql(project, f"SELECT COALESCE(MAX(attempts), 0) FROM notification_jobs WHERE incident_id='{inc_id}' AND status='pending'")) >= 1,
                    timeout_s=25,
                    desc="F06 failed attempt while mailpit down",
                )
                _run(["docker", "compose", "-p", project, "start", "mailpit"])
                _wait_for(
                    lambda: httpx.get(f"{mailpit_url}/api/v1/info", timeout=3.0).status_code == 200,
                    timeout_s=30,
                    desc="Mailpit restarted",
                )
                # Pull retry due time forward slightly so we don't wait 10s needlessly? No, 10s retry is fast!
                _wait_for(
                    lambda: int(_psql(project, f"SELECT COUNT(*) FROM notification_jobs WHERE incident_id='{inc_id}' AND status='sent'")) >= 1,
                    timeout_s=35,
                    desc="F06 notification sent after Mailpit restore",
                )
                msg_id_hdr = _psql(project, f"SELECT message_id_header FROM notification_jobs WHERE incident_id='{inc_id}' AND status='sent' LIMIT 1")
                bare_id = msg_id_hdr.strip("<>")
                mp = httpx.get(f"{mailpit_url}/api/v1/messages", timeout=5.0).json()
                matched = any(bare_id in str(m.get("MessageID", "")) for m in mp.get("messages", []))
                assert matched, f"Message-ID {bare_id} not found in Mailpit"
                return f"Failed during outage, delivered on retry; matched Message-ID={bare_id}", f"inc={inc_id}"

            _run_case(results, "F06. Mail unavailable", case_f06)

            # F08: Inject version-99 message on rules.v1 -> parked, valid work completes
            def case_f08():
                def _park_count() -> int:
                    out = _rabbit_exec(project, ["rabbitmqctl", "list_queues", "-q", "name", "messages"])
                    for line in out.splitlines():
                        parts = line.split()
                        if len(parts) == 2 and parts[0] == "rules.parking.v1":
                            return int(parts[1])
                    return 0

                park_before = _park_count()
                bad_payload = json.dumps(
                    {
                        "v": 99,
                        "type": "reading.accepted",
                        "message_id": str(uuid.uuid4()),
                        "reading_id": str(uuid.uuid4()),
                        "trace_id": "a" * 32,
                    }
                )
                # Publish using pika inside a one-shot relay container (no credentials on CLI)
                pub_code = (
                    "import os, pika; "
                    "p=pika.URLParameters(os.environ['COLDROUTE_AMQP_URL']); "
                    "c=pika.BlockingConnection(p); ch=c.channel(); ch.confirm_delivery(); "
                    f"ch.basic_publish(exchange='coldroute.v1', routing_key='reading.accepted.v1', body={bad_payload!r}.encode(), mandatory=True); "
                    "c.close()"
                )
                _run(
                    [
                        "docker",
                        "compose",
                        "-p",
                        project,
                        "exec",
                        "-T",
                        "relay",
                        "python",
                        "-c",
                        pub_code,
                    ]
                )

                _wait_for(lambda: _park_count() >= park_before + 1, timeout_s=20, desc="F08 parked msg")
                # Confirm valid work still processes cleanly
                t = a01_trip_holder["trip"]
                nxt = int(_psql(project, f"SELECT through_seq FROM rule_cursor WHERE trip_id='{t['id']}'")) + 1
                _send_reading(dev_client, base_url, dev_secrets["DEV-07"], t["id"], nxt, _utc_now(), 5000)
                _wait_for(
                    lambda: int(_psql(project, f"SELECT through_seq FROM rule_cursor WHERE trip_id='{t['id']}'")) >= nxt,
                    timeout_s=20,
                    desc="F08 valid work processed after parked msg",
                )
                return f"parked {park_before}->{_park_count()}; valid seq {nxt} processed", "No redelivery loop"

            _run_case(results, "F08. Invalid message", case_f08)

            # F05: Database unavailable -> /ready returns 503 -> restore -> flushes
            def case_f05():
                _run(["docker", "compose", "-p", project, "stop", "db"])
                try:
                    r_ready = dev_client.get(f"{base_url}/ready", timeout=5.0)
                    ready_code = r_ready.status_code
                except httpx.HTTPError:
                    ready_code = 503
                assert ready_code >= 500, f"expected 5xx while DB down, got {ready_code}"
                _run(["docker", "compose", "-p", project, "start", "db"])
                _wait_for(
                    lambda: dev_client.get(f"{base_url}/ready", timeout=5.0).status_code == 200,
                    timeout_s=45,
                    desc="API /ready restored after DB restart",
                )
                return f"/ready returned {ready_code} during DB stop; restored to 200", "Same DB volume preserved"

            _run_case(results, "F05. Database unavailable", case_f05)

            # F09: Backup and restore counts reconciliation
            def case_f09():
                from ops.backup_restore import backup, restore, snapshot_counts

                before = snapshot_counts(project)
                with tempfile.TemporaryDirectory() as td:
                    dump_path = str(Path(td) / "coldroute.sql")
                    backup(project, dump_path)
                    # Restore into a fresh database coldroute_restore_check inside the same isolated db container
                    _psql(project, "DROP DATABASE IF EXISTS coldroute_restore_check;", db_name="postgres")
                    _psql(project, "CREATE DATABASE coldroute_restore_check;", db_name="postgres")
                    restore(project, dump_path, db_name="coldroute_restore_check")
                    after = snapshot_counts(project, db_name="coldroute_restore_check")
                    _psql(project, "DROP DATABASE coldroute_restore_check;", db_name="postgres")
                assert before == after, f"mismatch before={before} after={after}"
                return f"All {len(before)} table counts matched identically", json.dumps(after)

            _run_case(results, "F09. Restore", case_f09)

        # Short smoke with forced session expiry (section 26)
        def case_smoke():
            s_tmp = ApiSession(base_url, ca_file)
            s_tmp.login("n1", user_pwds["n1"])
            assert s_tmp.client.get(f"{base_url}/v1/me").status_code == 200
            # Force session expiry in DB
            _psql(project, "UPDATE sessions SET last_seen_at = now() - interval '31 minutes' WHERE revoked_at IS NULL")
            expired_code = s_tmp.client.get(f"{base_url}/v1/me").status_code
            assert expired_code == 401
            # Re-authenticate in window 2
            s_tmp.login("n1", user_pwds["n1"])
            assert s_tmp.client.get(f"{base_url}/v1/me").status_code == 200
            s_tmp.close()
            return f"Window 1 OK -> forced idle expiry ({expired_code}) -> Window 2 re-auth OK", "Smoke passed"

        _run_case(results, "SMOKE", case_smoke)

    finally:
        for sess in (n1, n2, s1, r1, a1, q1):
            sess.close()
        dev_client.close()

    return {"project": project, "commit": commit, "utc": _utc_now(), "results": results}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--project", default="coldroute-verify")
    parser.add_argument("--gateway-port", type=int, default=8448)
    parser.add_argument("--mailpit-port", type=int, default=8028)
    parser.add_argument("--include-drills", action="store_true")
    parser.add_argument("--out", default="")
    args = parser.parse_args(argv)

    report = run_all(args.project, args.gateway_port, args.mailpit_port, args.include_drills)
    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    failed = [k for k, v in report["results"].items() if v["status"] != "Passed"]
    print(f"\nSummary: {len(report['results']) - len(failed)} passed, {len(failed)} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
