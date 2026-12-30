"""Transactional, opt-in events. Never contact the receiver on a business path."""

from __future__ import annotations

import datetime as dt
import logging
import uuid
from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from coldroute.config import get_settings
from coldroute.storage.db import session_scope
from coldroute.storage.models import TelemetryCounter, TelemetryOutbox
from coldroute.telemetry.allowlist import export_safe

logger = logging.getLogger(__name__)


def _count_drop(session: Session, now: dt.datetime) -> None:
    stmt = insert(TelemetryCounter).values(counter_name="dropped_events", value=1)
    session.execute(
        stmt.on_conflict_do_update(
            index_elements=[TelemetryCounter.counter_name],
            set_={"value": TelemetryCounter.value + 1, "updated_at": now},
        )
    )


def enqueue(session: Session, service: str, kind: str, **fields: Any) -> bool:
    settings = get_settings()
    if not settings.telemetry_enabled:
        return False
    now = dt.datetime.now(dt.UTC)
    event_id = uuid.uuid4().hex
    payload, error = export_safe(
        service,
        kind,
        {
            **fields,
            "timestamp": int(now.timestamp()),
            "event_id": event_id,
        },
    )
    # begin_nested flushes pending ORM changes. Do that first so failures in
    # business data are never caught as telemetry failures.
    session.flush()
    try:
        with session.begin_nested():
            # Reserve queue capacity across processes. A short lock timeout
            # bounds contention. A failed savepoint restores the previous timeout.
            prior = session.scalar(select(func.current_setting("lock_timeout")))
            session.execute(text("SET LOCAL lock_timeout = '200ms'"))
            session.execute(text("SELECT pg_advisory_xact_lock(1129468756, 1)"))
            depth = session.scalar(
                select(func.count())
                .select_from(TelemetryOutbox)
                .where(TelemetryOutbox.status.in_(("pending", "held")))
            )
            queued = error is None and (depth or 0) < settings.telemetry_queue_limit
            if queued:
                session.add(
                    TelemetryOutbox(
                        service_name=service, event_id=event_id, payload=payload, due_at=now
                    )
                )
                session.flush()
            else:
                _count_drop(session, now)
            session.execute(select(func.set_config("lock_timeout", prior, True)))
        return queued
    except SQLAlchemyError:
        logger.warning("telemetry_enqueue_failed")
        try:
            with session.begin_nested():
                prior = session.scalar(select(func.current_setting("lock_timeout")))
                session.execute(text("SET LOCAL lock_timeout = '200ms'"))
                _count_drop(session, now)
                session.execute(select(func.set_config("lock_timeout", prior, True)))
        except SQLAlchemyError:
            logger.warning("telemetry_drop_counter_unavailable")
        return False


def record_http(route: str, method: str, status: int, latency: float, trace: str) -> None:
    """Only router templates and generated identifiers. No request body or headers."""
    try:
        with session_scope() as session:
            enqueue(
                session,
                "api",
                "request",
                trace_id=trace,
                span_id=uuid.uuid4().hex[:16],
                method=method,
                route=route,
                status=status,
                latency_ms=latency,
            )
            if status in (401, 403):
                enqueue(
                    session,
                    "access",
                    "security",
                    actor="anonymous",
                    zone="fleet_console",
                    event="access_denied" if status == 403 else "auth_failure",
                )
    except SQLAlchemyError:
        logger.warning("telemetry_http_failed")
