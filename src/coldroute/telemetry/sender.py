"""Independent opt-in SentinelAI HTTPS sender with per-service key files and safe retry."""

from __future__ import annotations

import datetime as dt
import logging
import random
import signal
import time
import uuid
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy import select, update

from coldroute.config import Settings, get_settings
from coldroute.logging_utils import configure_logging, log_safe
from coldroute.storage.db import db_now, get_session_factory
from coldroute.storage.models import TelemetryOutbox
from coldroute.telemetry.allowlist import (
    SERVICE_KEY_FILES,
    TelemetryValidationError,
    build_safe_event,
    encode_packet,
)

logger = logging.getLogger("coldroute.telemetry.sender")


def load_service_key(keys_dir: Path | None, service_name: str) -> str | None:
    if keys_dir is None:
        return None
    filename = SERVICE_KEY_FILES.get(service_name)
    if not filename:
        return None
    path = keys_dir / filename
    if not path.exists():
        return None
    key = path.read_text(encoding="utf-8").strip()
    return key if key else None


def send_packet(
    *,
    client: httpx.Client,
    endpoint: str,
    api_key: str,
    events: list[dict[str, Any]],
) -> tuple[str, float | None, str | None]:
    """Send one validated packet to HTTPS /api/ingest (no redirects, explicit Content-Length).

    Returns (outcome, retry_after_seconds, error_code).
    outcome in: 'ok', 'retry', 'auth_paused', 'hold'.
    """
    try:
        body = encode_packet(events)
    except TelemetryValidationError as exc:
        return "hold", None, str(exc)

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "Content-Length": str(len(body)),
    }
    try:
        resp = client.post(endpoint, content=body, headers=headers, follow_redirects=False)
    except httpx.HTTPError as exc:
        return "retry", None, type(exc).__name__

    if 300 <= resp.status_code < 400:
        return "hold", None, f"redirect_refused_{resp.status_code}"
    if resp.status_code in (401, 403):
        return "auth_paused", None, f"http_{resp.status_code}"
    if resp.status_code == 429:
        ra = resp.headers.get("Retry-After")
        delay: float | None = None
        if ra:
            try:
                delay = max(1.0, float(ra))
            except ValueError:
                delay = 30.0
        return "retry", delay or 30.0, "http_429"
    if resp.status_code >= 500:
        return "retry", None, f"http_{resp.status_code}"
    if resp.status_code in (200, 201, 202):
        try:
            data = resp.json()
            accepted = data.get("accepted")
            duplicates = data.get("duplicates")
            if (
                isinstance(accepted, int)
                and not isinstance(accepted, bool)
                and isinstance(duplicates, int)
                and not isinstance(duplicates, bool)
                and accepted >= 0
                and duplicates >= 0
                and accepted + duplicates == len(events)
            ):
                return "ok", None, None
        except Exception:
            pass
        return "hold", None, "invalid_ack_counts"

    return "hold", None, f"http_{resp.status_code}"


def export_due_once(
    *,
    client: httpx.Client,
    settings: Settings,
    paused_services: set[str],
) -> dict[str, int]:
    """Claim and send due telemetry_outbox rows per service without touching business tables."""
    stats = {"sent": 0, "retried": 0, "held": 0, "auth_paused": 0}
    if not settings.telemetry_endpoint or not settings.telemetry_enabled:
        return stats
    if not settings.telemetry_endpoint.startswith("https://"):
        log_safe(logger, logging.ERROR, "telemetry_non_https_refused", service="telemetry")
        return stats

    session = get_session_factory()()
    claimed: list[dict[str, Any]] = []
    try:
        now = db_now(session)
        rows = (
            session.execute(
                select(TelemetryOutbox)
                .where(
                    TelemetryOutbox.status == "pending",
                    TelemetryOutbox.due_at <= now,
                    (TelemetryOutbox.lease_until.is_(None)) | (TelemetryOutbox.lease_until < now),
                )
                .order_by(TelemetryOutbox.due_at.asc())
                .limit(20)
                .with_for_update(skip_locked=True)
            )
            .scalars()
            .all()
        )
        for row in rows:
            if row.service_name in paused_services:
                continue
            lease_id = uuid.uuid4()
            row.lease_id = lease_id
            row.lease_until = now + dt.timedelta(seconds=settings.lease_seconds)
            row.attempts += 1
            claimed.append(
                {
                    "id": row.id,
                    "lease_id": lease_id,
                    "service_name": row.service_name,
                    "payload": row.payload,
                    "attempts": row.attempts,
                }
            )
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()

    for item in claimed:
        svc = item["service_name"]
        api_key = load_service_key(settings.telemetry_keys_dir, svc)
        if not api_key:
            paused_services.add(svc)
            _release_retry(item["id"], item["lease_id"], 60.0, "missing_key_file")
            stats["auth_paused"] += 1
            continue

        try:
            clean_event = build_safe_event(str(item["payload"].get("kind", "")), item["payload"])
        except TelemetryValidationError as exc:
            _hold_row(item["id"], item["lease_id"], str(exc))
            stats["held"] += 1
            continue

        outcome, ra_delay, err_code = send_packet(
            client=client,
            endpoint=settings.telemetry_endpoint,
            api_key=api_key,
            events=[clean_event],
        )
        if outcome == "ok":
            _mark_sent(item["id"], item["lease_id"])
            stats["sent"] += 1
        elif outcome == "auth_paused":
            paused_services.add(svc)
            _release_retry(item["id"], item["lease_id"], 300.0, err_code or "auth_paused")
            stats["auth_paused"] += 1
        elif outcome == "hold":
            _hold_row(item["id"], item["lease_id"], err_code or "invalid")
            stats["held"] += 1
        else:
            delay = ra_delay or min(300.0, float(2 ** min(item["attempts"], 7))) + random.uniform(
                0.0, 2.0
            )
            _release_retry(item["id"], item["lease_id"], delay, err_code or "retry")
            stats["retried"] += 1
    return stats


def _mark_sent(row_id: uuid.UUID, lease_id: uuid.UUID) -> None:
    session = get_session_factory()()
    try:
        now = db_now(session)
        session.execute(
            update(TelemetryOutbox)
            .where(TelemetryOutbox.id == row_id, TelemetryOutbox.lease_id == lease_id)
            .values(status="sent", acknowledged_at=now, lease_id=None, lease_until=None)
        )
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def _hold_row(row_id: uuid.UUID, lease_id: uuid.UUID, reason: str) -> None:
    session = get_session_factory()()
    try:
        session.execute(
            update(TelemetryOutbox)
            .where(TelemetryOutbox.id == row_id, TelemetryOutbox.lease_id == lease_id)
            .values(status="held", hold_reason=reason[:120], lease_id=None, lease_until=None)
        )
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def _release_retry(row_id: uuid.UUID, lease_id: uuid.UUID, delay: float, reason: str) -> None:
    session = get_session_factory()()
    try:
        now = db_now(session)
        session.execute(
            update(TelemetryOutbox)
            .where(TelemetryOutbox.id == row_id, TelemetryOutbox.lease_id == lease_id)
            .values(
                due_at=now + dt.timedelta(seconds=delay),
                hold_reason=reason[:120],
                lease_id=None,
                lease_until=None,
            )
        )
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def run_telemetry_sender_loop() -> int:
    configure_logging()
    settings = get_settings()
    if not settings.telemetry_enabled or not settings.telemetry_endpoint:
        log_safe(logger, logging.INFO, "telemetry_sender_disabled", service="telemetry")
        return 0

    verify: str | bool = (
        str(settings.telemetry_ca_file)
        if settings.telemetry_ca_file and settings.telemetry_ca_file.exists()
        else True
    )
    stop_flag = {"stop": False}
    paused: set[str] = set()

    def _stop(_sig: int, _frame: object) -> None:
        stop_flag["stop"] = True

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)

    with httpx.Client(verify=verify, timeout=10.0) as client:
        while not stop_flag["stop"]:
            try:
                export_due_once(client=client, settings=settings, paused_services=paused)
            except Exception as exc:
                log_safe(
                    logger,
                    logging.WARNING,
                    "telemetry_sender_error",
                    service="telemetry",
                    reason=type(exc).__name__,
                )
            time.sleep(settings.telemetry_poll_seconds)
    return 0
