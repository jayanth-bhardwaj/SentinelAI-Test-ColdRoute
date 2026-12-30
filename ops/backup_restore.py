#!/usr/bin/env python3
"""Consistent backup/restore and integrity reconciliation helper for ColdRoute (F09 / Issue 23)."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from typing import Any

TABLES = [
    "depots",
    "users",
    "vehicles",
    "devices",
    "trips",
    "readings",
    "rule_cursor",
    "gaps",
    "incidents",
    "incident_events",
    "api_receipts",
    "work_outbox",
    "worker_inbox",
    "notification_jobs",
    "audit_events",
    "telemetry_outbox",
]


def _psql_exec(project: str, db_name: str, sql: str) -> str:
    cmd = [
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
    return subprocess.run(cmd, check=True, capture_output=True, text=True).stdout.strip()


def snapshot_counts(project: str, db_name: str = "coldroute_db") -> dict[str, int]:
    sql = " UNION ALL ".join(
        f"SELECT '{t}' AS tbl, COUNT(*)::bigint AS cnt FROM {t}" for t in TABLES
    )
    out = _psql_exec(project, db_name, sql)
    counts: dict[str, int] = {}
    for line in out.splitlines():
        if "|" in line:
            tbl, cnt = line.split("|", 1)
            counts[tbl] = int(cnt)
    return counts


def snapshot_integrity(project: str, db_name: str = "coldroute_db") -> dict[str, Any]:
    """Compare table counts, cursor positions, critical receipt IDs, and unresolved mail."""
    counts = snapshot_counts(project, db_name)
    cursors_raw = _psql_exec(
        project,
        db_name,
        "SELECT trip_id::text || ':' || through_seq::text FROM rule_cursor ORDER BY trip_id",
    )
    receipts_raw = _psql_exec(
        project,
        db_name,
        "SELECT trip_id::text || ':' || seq::text || ':' || receipt_id::text FROM readings ORDER BY trip_id, seq",
    )
    unresolved_mail_raw = _psql_exec(
        project,
        db_name,
        "SELECT id::text || ':' || status FROM notification_jobs WHERE status IN ('pending', 'failed', 'uncertain') ORDER BY id",
    )
    return {
        "counts": counts,
        "cursors": cursors_raw.splitlines() if cursors_raw else [],
        "receipts": receipts_raw.splitlines() if receipts_raw else [],
        "unresolved_mail": unresolved_mail_raw.splitlines() if unresolved_mail_raw else [],
    }


def backup(project: str, out_file: str, db_name: str = "coldroute_db") -> None:
    cmd = [
        "docker",
        "compose",
        "-p",
        project,
        "exec",
        "-T",
        "db",
        "pg_dump",
        "-U",
        "postgres",
        "-d",
        db_name,
        "--clean",
        "--if-exists",
    ]
    with open(out_file, "wb") as fh:
        res = subprocess.run(cmd, stdout=fh, stderr=subprocess.PIPE, check=True)
        if res.stderr:
            sys.stderr.write(res.stderr.decode("utf-8", errors="replace"))


def restore(project: str, in_file: str, db_name: str = "coldroute_db") -> None:
    cmd = [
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
        "-v",
        "ON_ERROR_STOP=1",
    ]
    with open(in_file, "rb") as fh:
        subprocess.run(cmd, stdin=fh, check=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_cnt = sub.add_parser("counts")
    p_cnt.add_argument("--project", required=True)
    p_cnt.add_argument("--db-name", default="coldroute_db")

    p_int = sub.add_parser("integrity")
    p_int.add_argument("--project", required=True)
    p_int.add_argument("--db-name", default="coldroute_db")

    p_bkp = sub.add_parser("backup")
    p_bkp.add_argument("--project", required=True)
    p_bkp.add_argument("--out", required=True)
    p_bkp.add_argument("--db-name", default="coldroute_db")

    p_rst = sub.add_parser("restore")
    p_rst.add_argument("--project", required=True)
    p_rst.add_argument("--inp", required=True)
    p_rst.add_argument("--db-name", default="coldroute_db")

    args = parser.parse_args(argv)
    if args.cmd == "counts":
        print(json.dumps(snapshot_counts(args.project, args.db_name), indent=2))
    elif args.cmd == "integrity":
        print(json.dumps(snapshot_integrity(args.project, args.db_name), indent=2))
    elif args.cmd == "backup":
        backup(args.project, args.out, args.db_name)
        print(f"Backed up {args.project}/{args.db_name} to {args.out}")
    elif args.cmd == "restore":
        restore(args.project, args.inp, args.db_name)
        print(f"Restored {args.inp} into {args.project}/{args.db_name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
