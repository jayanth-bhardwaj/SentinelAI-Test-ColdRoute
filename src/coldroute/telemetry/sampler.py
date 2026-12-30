"""30-second gauge sampler reading only telemetry_gauges view and RabbitMQ monitor API."""

from __future__ import annotations

import logging
import signal
import time

import httpx
from sqlalchemy import text

from coldroute.config import Settings, get_settings
from coldroute.logging_utils import configure_logging, log_safe
from coldroute.storage.db import get_session_factory
from coldroute.telemetry.events import enqueue

logger = logging.getLogger("coldroute.telemetry.sampler")


def _fetch_ready_messages(settings: Settings) -> int | None:
    if not settings.amqp_monitor_url:
        return None
    url = f"{settings.amqp_monitor_url.rstrip('/')}/api/queues/%2F/rules.v1"
    try:
        resp = httpx.get(
            url,
            auth=(settings.amqp_monitor_user, settings.amqp_monitor_password),
            timeout=5.0,
        )
        if resp.status_code == 200:
            value = resp.json().get("messages_ready")
            if type(value) is int and value >= 0:
                return value
    except (httpx.HTTPError, ValueError, AttributeError):
        pass
    logger.warning("broker_gauge_unavailable")
    return None


def sample_gauges_once(settings: Settings) -> int:
    if not settings.telemetry_enabled:
        return 0
    ready_msgs = _fetch_ready_messages(settings)
    session = get_session_factory()()
    enqueued = 0
    try:
        row = (
            session.execute(
                text(
                    "SELECT oldest_work_age_seconds, missing_contact_count, pending_export_count "
                    "FROM telemetry_gauges"
                )
            )
            .mappings()
            .first()
        )
        samples = [
            ("ready_messages", ready_msgs),
            ("oldest_work", int(row["oldest_work_age_seconds"] or 0) if row else 0),
            ("missing_contact", int(row["missing_contact_count"] or 0) if row else 0),
            ("pending_export", int(row["pending_export_count"] or 0) if row else 0),
        ]
        for svc, value in samples:
            if value is not None and enqueue(session, svc, "metric", value=value):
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
