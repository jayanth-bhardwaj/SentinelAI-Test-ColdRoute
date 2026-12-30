"""30-second gauge sampler reading only telemetry_gauges view and RabbitMQ monitor API."""

from __future__ import annotations

import logging
import signal
import time
import uuid

import httpx
from sqlalchemy import text

from coldroute.config import Settings, get_settings
from coldroute.logging_utils import configure_logging, log_safe
from coldroute.storage.db import db_now, get_session_factory
from coldroute.storage.models import TelemetryOutbox
from coldroute.telemetry.allowlist import export_safe

logger = logging.getLogger("coldroute.telemetry.sampler")


def _fetch_ready_messages(settings: Settings) -> int:
    if not settings.amqp_monitor_url:
        return 0
    url = f"{settings.amqp_monitor_url.rstrip('/')}/api/queues/%2F/rules.v1"
    try:
        resp = httpx.get(
            url,
            auth=(settings.amqp_monitor_user, settings.amqp_monitor_password),
            timeout=5.0,
        )
        if resp.status_code == 200:
            return int(resp.json().get("messages_ready", 0))
    except Exception:
        pass
    return 0


def sample_gauges_once(settings: Settings) -> int:
    if not settings.telemetry_enabled:
        return 0
    session = get_session_factory()()
    enqueued = 0
    try:
        now = db_now(session)
        ts = int(now.timestamp())
        row = session.execute(
            text(
                "SELECT oldest_work_age_seconds, missing_contact_count, pending_export_count "
                "FROM telemetry_gauges"
            )
        ).mappings().first()
        ready_msgs = _fetch_ready_messages(settings)
        samples = [
            ("ready_messages", ready_msgs),
            ("oldest_work", int(row["oldest_work_age_seconds"] or 0) if row else 0),
            ("missing_contact", int(row["missing_contact_count"] or 0) if row else 0),
            ("pending_export", int(row["pending_export_count"] or 0) if row else 0),
        ]
        for svc, value in samples:
            ev_id = f"{svc}-{uuid.uuid4().hex[:12]}"
            clean, err = export_safe(
                svc,
                "metric",
                {"event_id": ev_id, "timestamp": ts, "value": value},
            )
            if clean and not err:
                session.add(
                    TelemetryOutbox(
                        service_name=svc,
                        event_id=ev_id,
                        payload=clean,
                        status="pending",
                        attempts=0,
                        due_at=now,
                    )
                )
                enqueued += 1
        session.commit()
        return enqueued
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def run_telemetry_sampler_loop() -> int:
    configure_logging()
    settings = get_settings()
    if not settings.telemetry_enabled:
        log_safe(logger, logging.INFO, "telemetry_sampler_disabled", service="telemetry")
        return 0
    stop_flag = {"stop": False}

    def _stop(_sig: int, _frame: object) -> None:
        stop_flag["stop"] = True

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)

    while not stop_flag["stop"]:
        try:
            sample_gauges_once(settings)
        except Exception as exc:
            log_safe(
                logger,
                logging.WARNING,
                "telemetry_sampler_error",
                service="telemetry",
                reason=type(exc).__name__,
            )
        time.sleep(settings.telemetry_sample_seconds)
    return 0
