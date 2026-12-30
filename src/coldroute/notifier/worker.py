"""Notifier worker: leased delivery to Mailpit, retries, uncertain handling, stale cancel."""

from __future__ import annotations

import datetime as dt
import logging
import random
import signal
import smtplib
import time
import uuid
from email.message import EmailMessage
from pathlib import Path

from sqlalchemy import select, update

from coldroute.config import Settings, get_settings
from coldroute.logging_utils import configure_logging, log_safe
from coldroute.storage.db import db_now, get_session_factory
from coldroute.storage.models import Incident, NotificationJob, Trip
from coldroute.telemetry.events import enqueue

logger = logging.getLogger("coldroute.notifier")
RETRY_DELAYS_SECONDS = [10, 30, 90, 270]
HEARTBEAT_FILE = Path("/tmp/heartbeat")


def _touch_heartbeat() -> None:
    try:
        HEARTBEAT_FILE.write_text(str(time.time()), encoding="utf-8")
    except OSError:
        pass


def claim_due_jobs(
    batch_size: int = 10, lease_seconds: int = 30
) -> list[dict]:
    session = get_session_factory()()
    claimed: list[dict] = []
    try:
        now = db_now(session)
        rows = (
            session.execute(
                select(NotificationJob)
                .where(
                    NotificationJob.status == "pending",
                    NotificationJob.next_due_at <= now,
                    (NotificationJob.lease_until.is_(None)) | (NotificationJob.lease_until < now),
                )
                .order_by(NotificationJob.next_due_at.asc())
                .limit(batch_size)
                .with_for_update(skip_locked=True)
            )
            .scalars()
            .all()
        )
        for job in rows:
            inc = session.get(Incident, job.incident_id)
            trip = session.get(Trip, inc.trip_id) if inc else None
            # Recheck escalation cancellation before sending
            if job.action == "escalation" and inc is not None:
                if inc.closed_at is not None:
                    job.status = "cancelled"
                    job.cancel_reason = "incident_closed"
                    continue
                if inc.acknowledged_at is not None:
                    job.status = "cancelled"
                    job.cancel_reason = "already_acknowledged"
                    continue
                if inc.recovered_at is not None:
                    job.status = "cancelled"
                    job.cancel_reason = "already_recovered"
                    continue

            lease_id = uuid.uuid4()
            job.lease_id = lease_id
            job.lease_until = now + dt.timedelta(seconds=lease_seconds)
            job.attempts += 1
            claimed.append(
                {
                    "id": job.id,
                    "lease_id": lease_id,
                    "attempts": job.attempts,
                    "action": job.action,
                    "recipient_email": job.recipient_email,
                    "message_id_header": job.message_id_header,
                    "incident_id": str(job.incident_id),
                    "incident_kind": inc.kind if inc else "unknown",
                    "incident_direction": inc.direction if inc else None,
                    "delayed_history": job.delayed_history,
                    "trip_reference": trip.reference if trip else "unknown",
                    "trace_id": job.trace_id,
                }
            )
        session.commit()
        return claimed
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def _build_email(job: dict, settings: Settings) -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = settings.mail_from
    msg["To"] = job["recipient_email"]
    msg["Message-ID"] = job["message_id_header"]
    msg["X-ColdRoute-Job-ID"] = str(job["id"])
    prefix = "[DELAYED HISTORY]" if job["delayed_history"] else "[ALERT]"
    if job["action"] == "escalation":
        prefix = "[ESCALATION]"
    elif job["action"] == "contact_lost":
        prefix = "[CONTACT LOST]"
    msg["Subject"] = f"{prefix} ColdRoute {job['trip_reference']} - {job['incident_kind']}"
    link = f"{settings.link_base_url.rstrip('/')}/incidents/{job['incident_id']}"
    msg.set_content(
        f"ColdRoute staging alert\n"
        f"Trip: {job['trip_reference']}\n"
        f"Incident: {job['incident_kind']} ({job['incident_direction'] or 'n/a'})\n"
        f"Action: {job['action']}\n"
        f"Job ID: {job['id']}\n"
        f"Review: {link}\n"
    )
    return msg


def _finalize_job(
    job_id: uuid.UUID,
    lease_id: uuid.UUID,
    *,
    status: str,
    error_code: str | None = None,
    next_due_delay: float | None = None,
) -> None:
    session = get_session_factory()()
    try:
        now = db_now(session)
        values: dict = {"status": status, "lease_id": None, "lease_until": None}
        if status == "sent":
            values["sent_at"] = now
            values["last_error_code"] = None
        if error_code:
            values["last_error_code"] = error_code[:64]
        if next_due_delay is not None:
            values["next_due_at"] = now + dt.timedelta(seconds=next_due_delay)
        trace = session.execute(
            update(NotificationJob)
            .where(NotificationJob.id == job_id, NotificationJob.lease_id == lease_id)
            .values(**values)
            .returning(NotificationJob.trace_id)
        ).scalar_one_or_none()
        if trace is not None:
            enqueue(
                session,
                "notifications",
                "log",
                trace_id=trace or None,
                level="info" if status == "sent" else "warning" if status == "pending" else "error",
                category="connection",
                code=f"notification_{status}",
            )
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def _recheck_and_renew_job(
    job_id: uuid.UUID,
    lease_id: uuid.UUID,
    action: str,
    incident_id: str,
    lease_seconds: int,
) -> tuple[bool, str]:
    """Issue 28: recheck lease ownership and cancellation right before SMTP send."""
    session = get_session_factory()()
    try:
        now = db_now(session)
        job = session.execute(
            select(NotificationJob)
            .where(NotificationJob.id == job_id, NotificationJob.lease_id == lease_id)
            .with_for_update()
        ).scalar_one_or_none()
        if job is None:
            return False, "lease_lost"
        if action == "escalation":
            inc = session.get(Incident, uuid.UUID(incident_id))
            if inc is not None:
                cancel_reason = (
                    "incident_closed"
                    if inc.closed_at is not None
                    else "already_acknowledged"
                    if inc.acknowledged_at is not None
                    else "already_recovered"
                    if inc.recovered_at is not None
                    else None
                )
                if cancel_reason is not None:
                    job.status = "cancelled"
                    job.cancel_reason = cancel_reason
                    job.lease_id = None
                    job.lease_until = None
                    session.commit()
                    return False, cancel_reason
        job.lease_until = now + dt.timedelta(seconds=lease_seconds)
        session.commit()
        return True, "ok"
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def deliver_due_once(settings: Settings, max_jobs: int = 10) -> dict[str, int]:
    """Claim one job at a time close to dispatch and recheck cancellation before SMTP send."""
    stats = {"sent": 0, "retried": 0, "failed": 0, "uncertain": 0, "cancelled": 0}
    for _ in range(max_jobs):
        claimed = claim_due_jobs(batch_size=1, lease_seconds=settings.lease_seconds)
        if not claimed:
            break
        job = claimed[0]
        ok, reason = _recheck_and_renew_job(
            job["id"],
            job["lease_id"],
            job["action"],
            job["incident_id"],
            settings.lease_seconds,
        )
        if not ok:
            if reason != "lease_lost":
                stats["cancelled"] += 1
            continue
        msg = _build_email(job, settings)
        body_sent_phase = False
        try:
            with smtplib.SMTP(
                settings.smtp_host,
                settings.smtp_port,
                timeout=settings.smtp_timeout_seconds,
            ) as client:
                client.ehlo()
                body_sent_phase = True
                client.send_message(msg)
            _finalize_job(job["id"], job["lease_id"], status="sent")
            stats["sent"] += 1
            log_safe(
                logger,
                logging.INFO,
                "notification_sent",
                service="notifier",
                job_id=str(job["id"]),
                incident_id=job["incident_id"],
                trace_id=job["trace_id"],
                attempt=job["attempts"],
            )
        except smtplib.SMTPServerDisconnected:
            # Ambiguous failure after connection accepted during body send
            if body_sent_phase:
                _finalize_job(
                    job["id"],
                    job["lease_id"],
                    status="uncertain",
                    error_code="smtp_disconnected_during_send",
                )
                stats["uncertain"] += 1
                log_safe(
                    logger,
                    logging.WARNING,
                    "notification_uncertain",
                    service="notifier",
                    job_id=str(job["id"]),
                    code="smtp_disconnected_during_send",
                )
            else:
                _handle_temp_failure(job, "smtp_disconnected", stats)
        except (OSError, smtplib.SMTPException) as exc:
            _handle_temp_failure(job, type(exc).__name__, stats)
    return stats


def _handle_temp_failure(job: dict, error_code: str, stats: dict[str, int]) -> None:
    attempt_idx = int(job["attempts"]) - 1
    if attempt_idx < len(RETRY_DELAYS_SECONDS):
        base = RETRY_DELAYS_SECONDS[attempt_idx]
        delay = base + random.uniform(0.0, min(2.0, base * 0.1))
        _finalize_job(
            job["id"],
            job["lease_id"],
            status="pending",
            error_code=error_code,
            next_due_delay=delay,
        )
        stats["retried"] += 1
        log_safe(
            logger,
            logging.WARNING,
            "notification_retry_scheduled",
            service="notifier",
            job_id=str(job["id"]),
            attempt=job["attempts"],
            code=error_code,
        )
    else:
        _finalize_job(
            job["id"],
            job["lease_id"],
            status="failed",
            error_code=error_code,
        )
        stats["failed"] += 1
        log_safe(
            logger,
            logging.ERROR,
            "notification_failed",
            service="notifier",
            job_id=str(job["id"]),
            attempt=job["attempts"],
            code=error_code,
        )


def run_notifier_loop() -> int:
    configure_logging()
    settings = get_settings()
    stop_flag = {"stop": False}

    def _handle_stop(signum: int, _frame: object) -> None:
        stop_flag["stop"] = True
        log_safe(logger, logging.INFO, "notifier_stopping", service="notifier")

    signal.signal(signal.SIGTERM, _handle_stop)
    signal.signal(signal.SIGINT, _handle_stop)

    log_safe(logger, logging.INFO, "notifier_started", service="notifier")
    while not stop_flag["stop"]:
        _touch_heartbeat()
        try:
            deliver_due_once(settings)
        except Exception as exc:
            log_safe(
                logger,
                logging.WARNING,
                "notifier_loop_error",
                service="notifier",
                reason=type(exc).__name__,
            )
        time.sleep(settings.notifier_poll_seconds)
    return 0
