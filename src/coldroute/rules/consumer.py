"""Rules worker consumer: transactional inbox, cursor drain, bounded retries, parking."""

from __future__ import annotations

import logging
import os
import signal
import time
import uuid
from pathlib import Path
from typing import Any

import pika
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from coldroute.config import Settings, get_settings
from coldroute.logging_utils import configure_logging, log_safe
from coldroute.relay.broker import (
    EXCHANGE_PARKING,
    EXCHANGE_RETRY,
    QUEUE_RULES,
    RETRY_TIERS,
    ROUTING_KEY_PARKED,
    open_blocking_connection,
    validate_work_message,
)
from coldroute.storage.db import db_now, get_session_factory
from coldroute.storage.models import Reading, WorkerInbox
from coldroute.storage.services import drain_ready

logger = logging.getLogger("coldroute.rules")
CONSUMER_GROUP = "rules.v1"
HEARTBEAT_FILE = Path("/tmp/heartbeat")


def _touch_heartbeat() -> None:
    try:
        HEARTBEAT_FILE.write_text(str(time.time()), encoding="utf-8")
    except OSError:
        pass


def _publish_with_confirm(
    channel: Any,
    exchange: str,
    routing_key: str,
    body: bytes,
    headers: dict[str, Any],
) -> None:
    channel.basic_publish(
        exchange=exchange,
        routing_key=routing_key,
        body=body,
        mandatory=True,
        properties=pika.BasicProperties(
            content_type="application/json",
            delivery_mode=2,
            headers=headers,
        ),
    )


def _park_message(channel: Any, body: bytes, reason: str, original_headers: dict[str, Any]) -> None:
    headers = dict(original_headers)
    headers["x-coldroute-park-reason"] = reason[:120]
    _publish_with_confirm(channel, EXCHANGE_PARKING, ROUTING_KEY_PARKED, body, headers)
    log_safe(
        logger,
        logging.WARNING,
        "rules_message_parked",
        service="rules",
        reason=reason[:120],
    )


def _process_valid_message(payload: dict[str, Any], settings: Settings) -> tuple[str, int]:
    """Execute inbox + mark ready + drain cursor inside ONE database transaction."""
    message_id = uuid.UUID(payload["message_id"])
    reading_id = uuid.UUID(payload["reading_id"])

    session = get_session_factory()()
    try:
        now = db_now(session)
        # Transactional inbox deduplication
        inserted = session.execute(
            pg_insert(WorkerInbox)
            .values(
                consumer_group=CONSUMER_GROUP,
                message_id=message_id,
                reading_id=reading_id,
                processed_at=now,
            )
            .on_conflict_do_nothing(index_elements=["consumer_group", "message_id"])
            .returning(WorkerInbox.message_id)
        ).scalar_one_or_none()

        if inserted is None:
            # Already processed; still check if reading needs drain? No, inbox guarantees commit happened.
            session.commit()
            return "duplicate", 0

        reading = session.execute(
            select(Reading).where(Reading.id == reading_id).with_for_update()
        ).scalar_one_or_none()
        if reading is None:
            raise LookupError("reading_not_found")

        if reading.ready_at is None:
            reading.ready_at = now
        session.flush()

        # Test-only fault hook for F04 (crash BEFORE commit)
        if (
            settings.env in ("verify", "test")
            and os.environ.get("COLDROUTE_TEST_FAULT_RULES_BEFORE_COMMIT") == "1"
        ):
            log_safe(
                logger,
                logging.WARNING,
                "test_fault_exit_before_commit",
                service="rules",
                message_id=str(message_id),
            )
            os._exit(43)

        drained, decisions = drain_ready(
            session,
            trip_id=reading.trip_id,
            cap=settings.drain_batch_cap,
            now_override=now,
        )
        session.commit()

        # Test-only fault hook for F04 (crash AFTER commit and BEFORE broker ack)
        if (
            settings.env in ("verify", "test")
            and os.environ.get("COLDROUTE_TEST_FAULT_RULES_AFTER_COMMIT") == "1"
        ):
            log_safe(
                logger,
                logging.WARNING,
                "test_fault_exit_after_commit",
                service="rules",
                message_id=str(message_id),
            )
            os._exit(44)

        for d in decisions:
            log_safe(
                logger,
                logging.INFO,
                "rule_decision",
                service="rules",
                code=d.kind,
                seq=d.seq,
                trace_id=d.trace_id,
                reading_id=d.reading_id,
            )
        return "processed", drained
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def handle_delivery(channel: Any, method: Any, properties: Any, body: bytes, settings: Settings) -> str:
    """Process a single AMQP delivery with manual ack, bounded retry, or immediate parking."""
    headers = dict(properties.headers or {}) if properties else {}
    ok, parsed = validate_work_message(body)
    if not ok:
        _park_message(channel, body, str(parsed), headers)
        channel.basic_ack(delivery_tag=method.delivery_tag)
        return "parked_invalid_schema"

    assert isinstance(parsed, dict)
    try:
        outcome, _drained = _process_valid_message(parsed, settings)
        channel.basic_ack(delivery_tag=method.delivery_tag)
        log_safe(
            logger,
            logging.INFO,
            "rules_delivery_ack",
            service="rules",
            event=outcome,
            message_id=parsed["message_id"],
            reading_id=parsed["reading_id"],
            trace_id=parsed["trace_id"],
        )
        return outcome
    except Exception as exc:
        retries = int(headers.get("x-coldroute-retries", 0))
        if retries < len(RETRY_TIERS):
            routing_key, _q = RETRY_TIERS[retries]
            next_headers = dict(headers)
            next_headers["x-coldroute-retries"] = retries + 1
            next_headers["x-coldroute-last-error"] = type(exc).__name__
            # Confirm retry copy BEFORE acknowledging current message
            _publish_with_confirm(channel, EXCHANGE_RETRY, routing_key, body, next_headers)
            channel.basic_ack(delivery_tag=method.delivery_tag)
            log_safe(
                logger,
                logging.WARNING,
                "rules_delivery_retried",
                service="rules",
                message_id=parsed["message_id"],
                attempt=retries + 1,
                reason=type(exc).__name__,
            )
            return "retried"
        _park_message(channel, body, f"retries_exhausted:{type(exc).__name__}", headers)
        channel.basic_ack(delivery_tag=method.delivery_tag)
        return "parked_retries_exhausted"


def run_rules_loop() -> int:
    configure_logging()
    settings = get_settings()
    stop_flag = {"stop": False}

    def _handle_stop(signum: int, _frame: object) -> None:
        stop_flag["stop"] = True
        log_safe(logger, logging.INFO, "rules_stopping", service="rules")

    signal.signal(signal.SIGTERM, _handle_stop)
    signal.signal(signal.SIGINT, _handle_stop)

    log_safe(logger, logging.INFO, "rules_started", service="rules")
    while not stop_flag["stop"]:
        _touch_heartbeat()
        conn: pika.BlockingConnection | None = None
        try:
            conn = open_blocking_connection(settings.amqp_url)
            channel = conn.channel()
            channel.confirm_delivery()
            channel.basic_qos(prefetch_count=settings.rules_prefetch)

            def _on_message(ch: Any, method: Any, props: Any, body: bytes) -> None:
                _touch_heartbeat()
                handle_delivery(ch, method, props, body, settings)

            channel.basic_consume(
                queue=QUEUE_RULES,
                on_message_callback=_on_message,
                auto_ack=False,
            )
            while not stop_flag["stop"] and conn.is_open:
                _touch_heartbeat()
                conn.process_data_events(time_limit=1.0)
        except Exception as exc:
            log_safe(
                logger,
                logging.WARNING,
                "rules_loop_error",
                service="rules",
                reason=type(exc).__name__,
            )
            time.sleep(2.0)
        finally:
            try:
                if conn and not conn.is_closed:
                    conn.close()
            except Exception:
                pass
    return 0
