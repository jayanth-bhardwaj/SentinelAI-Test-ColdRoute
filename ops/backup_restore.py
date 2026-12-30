#!/usr/bin/env python3
"""Consistent backup/restore and count reconciliation helper for ColdRoute (F09)."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys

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
    "work_outbox",
    "worker_inbox",
    "notification_jobs",
    "audit_events",
]


def snapshot_counts(project: str, db_name: str = "coldroute_db") -> dict[str, int]:
    sql = " UNION ALL ".join(
        f"SELECT '{t}' AS tbl, COUNT(*)::bigint AS cnt FROM {t}" for t in TABLES
    )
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
    res = subprocess.run(cmd, check=True, capture_output=True, text=True)
    counts: dict[str, int] = {}
    for line in res.stdout.strip().splitlines():
        if "|" in line:
            tbl, cnt = line.split("|", 1)
            counts[tbl] = int(cnt)
    return counts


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
    elif args.cmd == "backup":
        backup(args.project, args.out, args.db_name)
        print(f"Backed up {args.project}/{args.db_name} to {args.out}")
    elif args.cmd == "restore":
        restore(args.project, args.inp, args.db_name)
        print(f"Restored {args.inp} into {args.project}/{args.db_name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
