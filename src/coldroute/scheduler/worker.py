"""Scheduler checking contact loss (60s), escalation (120s), gaps (60s), and overdue work (120s)."""

from __future__ import annotations

import datetime as dt
import logging
import signal
import time
import uuid
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from coldroute.config import Settings, get_settings
from coldroute.logging_utils import configure_logging, log_safe
from coldroute.storage.db import db_now, get_session_factory
from coldroute.storage.models import (
    Device,
    Gap,
    Incident,
    IncidentEvent,
    Membership,
    NotificationJob,
    Reading,
    RuleCursor,
    Trip,
    User,
    WorkOutbox,
)
from coldroute.storage.services import record_audit, trip_effective_contact_time

logger = logging.getLogger("coldroute.scheduler")
HEARTBEAT_FILE = Path("/tmp/heartbeat")


def _touch_heartbeat() -> None:
    try:
        HEARTBEAT_FILE.write_text(str(time.time()), encoding="utf-8")
    except OSError:
        pass


def check_contact_loss(
    session: Session, settings: Settings, now_override: dt.datetime | None = None
) -> int:
    """Open one contact incident for active trips silent >= contact_loss_seconds."""
    now = now_override or db_now(session)
    active_trips = (
        session.execute(select(Trip).where(Trip.state == "active").order_by(Trip.id))
        .scalars()
        .all()
    )
    opened = 0
    for trip in active_trips:
        if trip.device_id is None or trip.started_at is None:
            continue
        device = session.get(Device, trip.device_id)
        ref_time = trip_effective_contact_time(trip, device)
        if ref_time is None:
            continue
        age_s = (now - ref_time.astimezone(dt.UTC)).total_seconds()
        if age_s < settings.contact_loss_seconds:
            continue

        existing = session.execute(
            select(Incident).where(
                Incident.trip_id == trip.id,
                Incident.kind == "contact",
                Incident.closed_at.is_(None),
            )
        ).scalar_one_or_none()
        if existing is not None:
            continue

        inc = Incident(
            trip_id=trip.id,
            kind="contact",
            started_at=ref_time.astimezone(dt.UTC),
            detected_at=now,
            trace_id="",
            version=1,
        )
        session.add(inc)
        session.flush()
        session.add(
            IncidentEvent(
                incident_id=inc.id,
                version=1,
                transition="contact_lost",
                actor_class="system",
                actor_id="scheduler",
                reason=f"no_contact_for_{int(age_s)}s",
                occurred_at=now,
                recorded_at=now,
            )
        )
        # Notify dispatchers first, supervisors second
        for role_name, offset_s in (("dispatcher", 0), ("supervisor", 1)):
            users = (
                session.execute(
                    select(User)
                    .join(Membership, Membership.user_id == User.id)
                    .where(
                        Membership.depot_id == trip.origin_depot_id,
                        Membership.role == role_name,
                        User.active.is_(True),
                    )
                )
                .scalars()
                .all()
            )
            for user in users:
                exists = session.execute(
                    select(NotificationJob).where(
                        NotificationJob.incident_id == inc.id,
                        NotificationJob.action == "contact_lost",
                        NotificationJob.recipient_user_id == user.id,
                    )
                ).scalar_one_or_none()
                if exists is None:
                    job_id = uuid.uuid4()
                    session.add(
                        NotificationJob(
                            id=job_id,
                            incident_id=inc.id,
                            action="contact_lost",
                            recipient_user_id=user.id,
                            recipient_email=user.email,
                            trace_id="",
                            delayed_history=False,
                            message_id_header=f"<{job_id}@coldroute.test>",
                            status="pending",
                            attempts=0,
                            next_due_at=now + dt.timedelta(seconds=offset_s),
                        )
                    )
        opened += 1
        log_safe(
            logger,
            logging.WARNING,
            "contact_loss_opened",
            service="scheduler",
            trip_id=str(trip.id),
            incident_id=str(inc.id),
        )
    session.flush()
    return opened


def check_escalations(
    session: Session, settings: Settings, now_override: dt.datetime | None = None
) -> int:
    """Escalate unacknowledged, unrecovered incidents aged >= escalation_seconds once."""
    now = now_override or db_now(session)
    cutoff = now - dt.timedelta(seconds=settings.escalation_seconds)
    candidates = (
        session.execute(
            select(Incident)
            .where(
                Incident.closed_at.is_(None),
                Incident.acknowledged_at.is_(None),
                Incident.recovered_at.is_(None),
                Incident.escalated_at.is_(None),
                Incident.detected_at <= cutoff,
            )
            .order_by(Incident.id)
            .with_for_update(skip_locked=True)
        )
        .scalars()
        .all()
    )
    escalated = 0
    for inc in candidates:
        trip = session.get(Trip, inc.trip_id)
        if trip is None:
            continue
        inc.escalated_at = now
        inc.version += 1
        session.add(
            IncidentEvent(
                incident_id=inc.id,
                version=inc.version,
                transition="escalated",
                actor_class="system",
                actor_id="scheduler",
                reason=f"unanswered_after_{settings.escalation_seconds}s",
                trace_id=inc.trace_id,
                occurred_at=now,
                recorded_at=now,
            )
        )
        supervisors = (
            session.execute(
                select(User)
                .join(Membership, Membership.user_id == User.id)
                .where(
                    Membership.depot_id == trip.origin_depot_id,
                    Membership.role == "supervisor",
                    User.active.is_(True),
                )
            )
            .scalars()
            .all()
        )
        for sup in supervisors:
            exists = session.execute(
                select(NotificationJob).where(
                    NotificationJob.incident_id == inc.id,
                    NotificationJob.action == "escalation",
                    NotificationJob.recipient_user_id == sup.id,
                )
            ).scalar_one_or_none()
            if exists is None:
                job_id = uuid.uuid4()
                session.add(
                    NotificationJob(
                        id=job_id,
                        incident_id=inc.id,
                        action="escalation",
                        recipient_user_id=sup.id,
                        recipient_email=sup.email,
                        trace_id=inc.trace_id,
                        delayed_history=False,
                        message_id_header=f"<{job_id}@coldroute.test>",
                        status="pending",
                        attempts=0,
                        next_due_at=now,
                    )
                )
        escalated += 1
        log_safe(
            logger,
            logging.WARNING,
            "incident_escalated",
            service="scheduler",
            incident_id=str(inc.id),
            trip_id=str(trip.id),
            trace_id=inc.trace_id,
        )
    session.flush()
    return escalated


def check_gaps(
    session: Session, settings: Settings, now_override: dt.datetime | None = None
) -> int:
    """Open one gap review row when a higher ready reading waits > gap_review_seconds."""
    now = now_override or db_now(session)
    cutoff = now - dt.timedelta(seconds=settings.gap_review_seconds)
    cursors = (
        session.execute(
            select(RuleCursor, Trip)
            .join(Trip, Trip.id == RuleCursor.trip_id)
            .where(Trip.state.in_(("active", "finishing")))
        )
        .all()
    )
    opened = 0
    for cursor, trip in cursors:
        next_expected = int(cursor.through_seq) + 1
        waiting_row = (
            session.execute(
                select(func.min(Reading.seq), func.min(Reading.ready_at)).where(
                    Reading.trip_id == trip.id,
                    Reading.ready_at.is_not(None),
                    Reading.processed_at.is_(None),
                    Reading.seq > next_expected,
                    Reading.ready_at <= cutoff,
                )
            )
            .first()
        )
        if not waiting_row or waiting_row[0] is None:
            # Issue 05: detect trailing gap on finishing trips when final_seq exceeds cursor.
            if (
                trip.state == "finishing"
                and trip.final_seq is not None
                and int(trip.final_seq) >= next_expected
                and trip.finishing_at is not None
                and trip.finishing_at.astimezone(dt.UTC) <= cutoff
            ):
                gap_to = int(trip.final_seq)
            else:
                continue
        else:
            min_ready_seq = int(waiting_row[0])
            gap_to = min_ready_seq - 1
            if gap_to < next_expected:
                continue
        existing = session.execute(
            select(Gap).where(
                Gap.trip_id == trip.id,
                Gap.from_seq == next_expected,
                Gap.resolved_at.is_(None),
            )
        ).scalar_one_or_none()
        if existing is not None:
            continue
        gap = Gap(
            trip_id=trip.id,
            from_seq=next_expected,
            to_seq=gap_to,
            detected_at=now,
        )
        session.add(gap)
        session.flush()
        record_audit(
            session,
            actor_class="system",
            actor_ref="scheduler",
            action="gap_opened",
            entity_type="gap",
            entity_id=str(gap.id),
            detail_note=f"trip={trip.reference};seqs={next_expected}-{gap_to}",
            occurred_at=now,
        )
        opened += 1
        log_safe(
            logger,
            logging.WARNING,
            "gap_review_opened",
            service="scheduler",
            trip_id=str(trip.id),
            seq=next_expected,
        )
    session.flush()
    return opened


def check_overdue_work(
    session: Session, settings: Settings, now_override: dt.datetime | None = None
) -> int:
    """Bounded automatic repair: re-due unready outbox rows older than overdue_work_seconds."""
    now = now_override or db_now(session)
    cutoff = now - dt.timedelta(seconds=settings.overdue_work_seconds)
    stale_outbox = (
        session.execute(
            select(WorkOutbox)
            .join(Reading, Reading.id == WorkOutbox.reading_id)
            .where(
                Reading.ready_at.is_(None),
                Reading.received_at <= cutoff,
                WorkOutbox.published_at.is_not(None),
                WorkOutbox.attempts < 5,
            )
            .limit(20)
            .with_for_update(skip_locked=True)
        )
        .scalars()
        .all()
    )
    repaired = 0
    for row in stale_outbox:
        row.published_at = None
        row.due_at = now
        row.lease_id = None
        row.lease_until = None
        repaired += 1
    session.flush()
    return repaired


def run_scheduler_tick(settings: Settings, now_override: dt.datetime | None = None) -> dict[str, int]:
    session = get_session_factory()()
    try:
        contact = check_contact_loss(session, settings, now_override)
        escalations = check_escalations(session, settings, now_override)
        gaps = check_gaps(session, settings, now_override)
        repaired = check_overdue_work(session, settings, now_override)
        session.commit()
        return {
            "contact_opened": contact,
            "escalated": escalations,
            "gaps_opened": gaps,
            "work_repaired": repaired,
        }
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def run_scheduler_loop() -> int:
    configure_logging()
    settings = get_settings()
    stop_flag = {"stop": False}

    def _handle_stop(signum: int, _frame: object) -> None:
        stop_flag["stop"] = True
        log_safe(logger, logging.INFO, "scheduler_stopping", service="scheduler")

    signal.signal(signal.SIGTERM, _handle_stop)
    signal.signal(signal.SIGINT, _handle_stop)

    log_safe(logger, logging.INFO, "scheduler_started", service="scheduler")
    while not stop_flag["stop"]:
        _touch_heartbeat()
        try:
            run_scheduler_tick(settings)
        except Exception as exc:
            log_safe(
                logger,
                logging.WARNING,
                "scheduler_tick_error",
                service="scheduler",
                reason=type(exc).__name__,
            )
        time.sleep(settings.scheduler_poll_seconds)
    return 0
