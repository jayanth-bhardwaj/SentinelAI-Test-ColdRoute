"""Outbox relay worker with mandatory routing, publisher confirms, and lease fencing."""

from __future__ import annotations

import datetime as dt
import json
import logging
import os
import signal
import time
import uuid
from pathlib import Path

import pika
from pika.exceptions import NackError, UnroutableError
from sqlalchemy import select, update

from coldroute.config import Settings, get_settings
from coldroute.logging_utils import configure_logging, log_safe
from coldroute.relay.broker import EXCHANGE_MAIN, open_blocking_connection
from coldroute.storage.db import db_now, get_session_factory
from coldroute.storage.models import WorkOutbox
from coldroute.telemetry.events import enqueue

logger = logging.getLogger("coldroute.relay")
HEARTBEAT_FILE = Path("/tmp/heartbeat")


def _touch_heartbeat() -> None:
    try:
        HEARTBEAT_FILE.write_text(str(time.time()), encoding="utf-8")
    except OSError:
        pass


def claim_due_outbox(batch_size: int = 20, lease_seconds: int = 30) -> list[tuple[uuid.UUID, uuid.UUID, dict]]:
    """Claim due outbox rows with FOR UPDATE SKIP LOCKED and commit the lease."""
    session = get_session_factory()()
    claimed: list[tuple[uuid.UUID, uuid.UUID, dict]] = []
    try:
        now = db_now(session)
        rows = (
            session.execute(
                select(WorkOutbox)
                .where(
                    WorkOutbox.published_at.is_(None),
                    WorkOutbox.due_at <= now,
                    (WorkOutbox.lease_until.is_(None)) | (WorkOutbox.lease_until < now),
                )
                .order_by(WorkOutbox.due_at.asc())
                .limit(batch_size)
                .with_for_update(skip_locked=True)
            )
            .scalars()
            .all()
        )
        for row in rows:
            lease_id = uuid.uuid4()
            row.lease_id = lease_id
            row.lease_until = now + dt.timedelta(seconds=lease_seconds)
            row.attempts += 1
            payload = {
                "v": row.schema_version,
                "type": "reading.accepted",
                "message_id": str(row.message_id),
                "reading_id": str(row.reading_id),
                "trace_id": row.trace_id,
            }
            claimed.append((row.id, lease_id, {"routing_key": row.routing_key, "payload": payload, "attempts": row.attempts}))
        session.commit()
        return claimed
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def mark_published(outbox_id: uuid.UUID, lease_id: uuid.UUID) -> bool:
    session = get_session_factory()()
    try:
        now = db_now(session)
        trace = session.execute(
            update(WorkOutbox)
            .where(
                WorkOutbox.id == outbox_id,
                WorkOutbox.lease_id == lease_id,
                WorkOutbox.published_at.is_(None),
            )
            .values(published_at=now, lease_id=None, lease_until=None, last_error=None)
            .returning(WorkOutbox.trace_id)
        ).scalar_one_or_none()
        if trace:
            enqueue(
                session,
                "relay",
                "log",
                trace_id=trace,
                level="info",
                category="connection",
                code="relay_published",
            )
        session.commit()
        return trace is not None
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def mark_failed(outbox_id: uuid.UUID, lease_id: uuid.UUID, error_code: str, attempts: int) -> None:
    delay_s = min(60, 2 ** min(attempts, 5))
    session = get_session_factory()()
    try:
        now = db_now(session)
        trace = session.execute(
            update(WorkOutbox)
            .where(WorkOutbox.id == outbox_id, WorkOutbox.lease_id == lease_id)
            .values(
                lease_id=None,
                lease_until=None,
                due_at=now + dt.timedelta(seconds=delay_s),
                last_error=error_code[:120],
            )
            .returning(WorkOutbox.trace_id)
        ).scalar_one_or_none()
        if trace:
            enqueue(
                session,
                "relay",
                "log",
                trace_id=trace,
                level="warning",
                category="connection",
                code="publish_retry",
            )
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def publish_due_once(channel: pika.adapters.blocking_connection.BlockingChannel, settings: Settings) -> int:
    """Publish one batch of due outbox items using mandatory routing + confirms."""
    claimed = claim_due_outbox(batch_size=25, lease_seconds=settings.lease_seconds)
    published_count = 0
    for outbox_id, lease_id, item in claimed:
        body = json.dumps(item["payload"], separators=(",", ":")).encode("utf-8")
        try:
            channel.basic_publish(
                exchange=EXCHANGE_MAIN,
                routing_key=item["routing_key"],
                body=body,
                mandatory=True,
                properties=pika.BasicProperties(
                    content_type="application/json",
                    delivery_mode=2,  # persistent
                    message_id=item["payload"]["message_id"],
                ),
            )
        except (UnroutableError, NackError) as exc:
            err_code = "unroutable" if isinstance(exc, UnroutableError) else "broker_nack"
            mark_failed(outbox_id, lease_id, err_code, item["attempts"])
            log_safe(
                logger,
                logging.WARNING,
                "relay_publish_rejected",
                service="relay",
                message_id=item["payload"]["message_id"],
                trace_id=item["payload"]["trace_id"],
                code=err_code,
            )
            continue
        except Exception as exc:
            mark_failed(outbox_id, lease_id, type(exc).__name__, item["attempts"])
            raise

        # Test-only fault hook for F03 (lost confirm after broker accepted publish)
        if (
            settings.env in ("verify", "test")
            and os.environ.get("COLDROUTE_TEST_FAULT_RELAY_AFTER_CONFIRM") == "1"
        ):
            log_safe(
                logger,
                logging.WARNING,
                "test_fault_exit_after_confirm",
                service="relay",
                message_id=item["payload"]["message_id"],
            )
            os._exit(42)

        mark_published(outbox_id, lease_id)
        published_count += 1
        log_safe(
            logger,
            logging.INFO,
            "relay_published",
            service="relay",
            message_id=item["payload"]["message_id"],
            trace_id=item["payload"]["trace_id"],
            reading_id=item["payload"]["reading_id"],
        )
    return published_count


def run_relay_loop() -> int:
    configure_logging()
    settings = get_settings()
    stop_flag = {"stop": False}

    def _handle_stop(signum: int, _frame: object) -> None:
        stop_flag["stop"] = True
        log_safe(logger, logging.INFO, "relay_stopping", service="relay")

    signal.signal(signal.SIGTERM, _handle_stop)
    signal.signal(signal.SIGINT, _handle_stop)

    conn: pika.BlockingConnection | None = None
    channel = None
    log_safe(logger, logging.INFO, "relay_started", service="relay")

    while not stop_flag["stop"]:
        _touch_heartbeat()
        try:
            if conn is None or conn.is_closed:
                conn = open_blocking_connection(settings.amqp_url)
                channel = conn.channel()
                channel.confirm_delivery()
            assert channel is not None
            count = publish_due_once(channel, settings)
            conn.process_data_events(time_limit=0)
            if count == 0:
                time.sleep(settings.relay_poll_seconds)
        except Exception as exc:
            log_safe(
                logger,
                logging.WARNING,
                "relay_loop_error",
                service="relay",
                reason=type(exc).__name__,
            )
            try:
                if conn and not conn.is_closed:
                    conn.close()
            except Exception:
                pass
            conn = None
            channel = None
            time.sleep(2.0)

    try:
        if conn and not conn.is_closed:
            conn.close()
    except Exception:
        pass
    return 0
