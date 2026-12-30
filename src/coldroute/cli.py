"""Single CLI entrypoint for all ColdRoute runtime processes and maintenance commands."""

from __future__ import annotations

import argparse
import json
import os
import sys

from alembic import command as alembic_command
from alembic.config import Config as AlembicConfig


def _cmd_migrate() -> int:
    cfg = AlembicConfig("alembic.ini")
    alembic_command.upgrade(cfg, "head")
    print("Migrations applied to head.")
    return 0


def _cmd_seed() -> int:
    from coldroute.config import get_settings
    from coldroute.storage.db import session_scope
    from coldroute.storage.seed import seed_database

    settings = get_settings()
    with session_scope() as session:
        counts = seed_database(session, settings)
    print(json.dumps({"status": "seeded", "counts": counts}))
    return 0


def _cmd_api() -> int:
    import uvicorn

    port = int(os.environ.get("COLDROUTE_API_PORT", "8000"))
    uvicorn.run(
        "coldroute.api.app:app",
        host="0.0.0.0",
        port=port,
        log_level="info",
        proxy_headers=True,
    )
    return 0


def _cmd_cleanup() -> int:
    from coldroute.storage.cleanup import purge_expired_api_receipts, purge_sent_telemetry
    from coldroute.storage.db import session_scope

    with session_scope() as session:
        receipts_removed = purge_expired_api_receipts(session)
        telemetry_removed = purge_sent_telemetry(session)
    print(
        json.dumps(
            {
                "status": "cleaned",
                "expired_api_receipts_removed": receipts_removed,
                "sent_telemetry_removed": telemetry_removed,
            }
        )
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="coldroute", description="ColdRoute process launcher")
    parser.add_argument(
        "command",
        choices=[
            "migrate",
            "seed",
            "cleanup",
            "api",
            "relay",
            "rules",
            "scheduler",
            "notifier",
            "edge",
            "telemetry-sender",
            "telemetry-sampler",
        ],
    )
    args = parser.parse_args(argv)

    if args.command == "migrate":
        return _cmd_migrate()
    if args.command == "seed":
        return _cmd_seed()
    if args.command == "cleanup":
        return _cmd_cleanup()
    if args.command == "api":
        return _cmd_api()
    if args.command == "relay":
        from coldroute.relay.worker import run_relay_loop

        return run_relay_loop()
    if args.command == "rules":
        from coldroute.rules.consumer import run_rules_loop

        return run_rules_loop()
    if args.command == "scheduler":
        from coldroute.scheduler.worker import run_scheduler_loop

        return run_scheduler_loop()
    if args.command == "notifier":
        from coldroute.notifier.worker import run_notifier_loop

        return run_notifier_loop()
    if args.command == "edge":
        from edge.recorder import run_edge_loop

        return run_edge_loop()
    if args.command == "telemetry-sender":
        from coldroute.telemetry.sender import run_telemetry_sender_loop

        return run_telemetry_sender_loop()
    if args.command == "telemetry-sampler":
        from coldroute.telemetry.sampler import run_telemetry_sampler_loop

        return run_telemetry_sampler_loop()
    return 1


if __name__ == "__main__":
    sys.exit(main())
