"""Transactional domain services for readings, cursor drain, incidents, trips, and gaps."""

from __future__ import annotations

import datetime as dt
import uuid
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from coldroute.domain.models import CursorState, Policy, RuleDecision, SampleInput, TripState
from coldroute.domain.rules import evaluate_sample, reset_streaks_for_skip
from coldroute.domain.transitions import (
    can_accept_reading,
    can_cancel,
    can_complete,
    can_dispatch,
    can_finish,
)
from coldroute.security import actor_alias, generate_trace_id, reading_payload_digest
from coldroute.storage.db import db_now
from coldroute.storage.models import (
    AuditEvent,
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
from coldroute.telemetry.events import enqueue


class ServiceError(Exception):
    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        *,
        current_version: int | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.current_version = current_version


@dataclass(frozen=True)
class AcceptResult:
    http_status: int
    receipt_id: uuid.UUID
    seq: int
    status: str  # "accepted" | "duplicate"
    trace_id: str
    reading_id: uuid.UUID


def record_audit(
    session: Session,
    *,
    actor_class: str,
    actor_ref: str,
    action: str,
    entity_type: str,
    entity_id: str,
    before_version: int | None = None,
    after_version: int | None = None,
    reason_code: str | None = None,
    detail_note: str | None = None,
    trace_id: str = "",
    occurred_at: dt.datetime | None = None,
) -> AuditEvent:
    ev = AuditEvent(
        occurred_at=occurred_at or db_now(session),
        actor_class=actor_class,
        actor_ref=actor_ref,
        action=action,
        entity_type=entity_type,
        entity_id=entity_id,
        before_version=before_version,
        after_version=after_version,
        reason_code=reason_code,
        detail_note=detail_note,
        trace_id=trace_id,
    )
    session.add(ev)
    return ev


def _enqueue_initial_incident_jobs(
    session: Session,
    *,
    trip: Trip,
    incident: Incident,
    action: str,
    now: dt.datetime,
    delayed_history: bool = False,
    roles: tuple[str, ...] = ("dispatcher", "supervisor"),
) -> int:
    recipients = (
        session.execute(
            select(User)
            .join(Membership, Membership.user_id == User.id)
            .where(
                Membership.depot_id == trip.origin_depot_id,
                Membership.role.in_(roles),
                User.active.is_(True),
            )
            .distinct()
        )
        .scalars()
        .all()
    )
    created = 0
    for user in recipients:
        exists = session.execute(
            select(NotificationJob).where(
                NotificationJob.incident_id == incident.id,
                NotificationJob.action == action,
                NotificationJob.recipient_user_id == user.id,
            )
        ).scalar_one_or_none()
        if exists is None:
            job_id = uuid.uuid4()
            session.add(
                NotificationJob(
                    id=job_id,
                    incident_id=incident.id,
                    action=action,
                    recipient_user_id=user.id,
                    recipient_email=user.email,
                    trace_id=incident.trace_id,
                    delayed_history=delayed_history,
                    message_id_header=f"<{job_id}@coldroute.test>",
                    status="pending",
                    attempts=0,
                    next_due_at=now,
                )
            )
            created += 1
    if created == 0:
        record_audit(
            session,
            actor_class="system",
            actor_ref="notifier_roster",
            action="empty_recipient_roster",
            entity_type="incident",
            entity_id=str(incident.id),
            reason_code="config_fault",
            trace_id=incident.trace_id,
            occurred_at=now,
        )
    return created


def dispatch_trip(
    session: Session,
    *,
    trip_id: uuid.UUID,
    expected_version: int,
    actor_user_id: uuid.UUID,
    device_id: uuid.UUID | None = None,
    now_override: dt.datetime | None = None,
) -> Trip:
    """Lock trip, vehicle, and device; verify exclusive assignment; freeze policy."""
    now = now_override or db_now(session)

    trip = session.execute(
        select(Trip).where(Trip.id == trip_id).with_for_update().execution_options(populate_existing=True)
    ).scalar_one_or_none()
    if trip is None:
        raise ServiceError(404, "trip_not_found", "Trip not found")
    if trip.version != expected_version:
        raise ServiceError(
            412,
            "version_conflict",
            "Trip version is stale; reload before retrying",
            current_version=trip.version,
        )
    if not can_dispatch(TripState(trip.state)):
        raise ServiceError(
            409,
            "invalid_transition",
            f"Cannot dispatch trip in state '{trip.state}'",
            current_version=trip.version,
        )

    # Resolve active device for the vehicle if not explicitly passed
    if device_id is not None:
        device = session.execute(
            select(Device).where(Device.id == device_id).with_for_update()
        ).scalar_one_or_none()
        if device is None:
            raise ServiceError(404, "device_not_found", "Device not found")
    else:
        device = session.execute(
            select(Device)
            .where(Device.vehicle_id == trip.vehicle_id, Device.disabled_at.is_(None))
            .with_for_update()
        ).scalar_one_or_none()
        if device is None:
            raise ServiceError(409, "no_active_device", "Vehicle has no active paired device")

    if device.disabled_at is not None:
        raise ServiceError(409, "device_disabled", "Device is disabled")
    if device.vehicle_id is not None and device.vehicle_id != trip.vehicle_id:
        raise ServiceError(409, "device_vehicle_mismatch", "Device is paired to a different vehicle")

    # Ensure neither vehicle nor device has an active/finishing trip
    busy_vehicle = session.execute(
        select(Trip.id).where(
            Trip.vehicle_id == trip.vehicle_id,
            Trip.state.in_(("active", "finishing")),
            Trip.id != trip.id,
        )
    ).scalar_one_or_none()
    if busy_vehicle is not None:
        raise ServiceError(409, "vehicle_busy", "Vehicle already has an active or finishing trip")

    busy_device = session.execute(
        select(Trip.id).where(
            Trip.device_id == device.id,
            Trip.state.in_(("active", "finishing")),
            Trip.id != trip.id,
        )
    ).scalar_one_or_none()
    if busy_device is not None:
        raise ServiceError(409, "device_busy", "Device is already assigned to an active trip")

    before_v = trip.version
    trip.device_id = device.id
    trip.state = TripState.ACTIVE.value
    trip.started_at = now
    trip.version = before_v + 1

    # Ensure rule cursor exists at 0
    cursor = session.execute(
        select(RuleCursor).where(RuleCursor.trip_id == trip.id)
    ).scalar_one_or_none()
    if cursor is None:
        session.add(RuleCursor(trip_id=trip.id, through_seq=0, updated_at=now))

    record_audit(
        session,
        actor_class="user",
        actor_ref=actor_alias(str(actor_user_id)),
        action="trip_dispatched",
        entity_type="trip",
        entity_id=str(trip.id),
        before_version=before_v,
        after_version=trip.version,
        occurred_at=now,
    )
    try:
        session.flush()
    except IntegrityError as exc:
        raise ServiceError(
            409,
            "assignment_conflict",
            "Vehicle or device was concurrently assigned to another active trip",
        ) from exc
    return trip


def cancel_trip(
    session: Session,
    *,
    trip_id: uuid.UUID,
    expected_version: int,
    actor_user_id: uuid.UUID,
    reason: str,
) -> Trip:
    now = db_now(session)
    trip = session.execute(
        select(Trip).where(Trip.id == trip_id).with_for_update().execution_options(populate_existing=True)
    ).scalar_one_or_none()
    if trip is None:
        raise ServiceError(404, "trip_not_found", "Trip not found")
    if trip.version != expected_version:
        raise ServiceError(
            412, "version_conflict", "Trip version is stale", current_version=trip.version
        )
    if not can_cancel(TripState(trip.state)):
        raise ServiceError(
            409,
            "invalid_transition",
            f"Cannot cancel trip in state '{trip.state}'",
            current_version=trip.version,
        )
    before_v = trip.version
    trip.state = TripState.CANCELLED.value
    trip.cancel_reason = reason.strip()
    trip.version = before_v + 1
    record_audit(
        session,
        actor_class="user",
        actor_ref=actor_alias(str(actor_user_id)),
        action="trip_cancelled",
        entity_type="trip",
        entity_id=str(trip.id),
        before_version=before_v,
        after_version=trip.version,
        reason_code="cancelled",
        detail_note=reason.strip(),
        occurred_at=now,
    )
    session.flush()
    return trip


def finish_trip(
    session: Session,
    *,
    trip_id: uuid.UUID,
    expected_version: int,
    actor_user_id: uuid.UUID,
    final_seq: int,
) -> Trip:
    now = db_now(session)
    trip = session.execute(
        select(Trip).where(Trip.id == trip_id).with_for_update().execution_options(populate_existing=True)
    ).scalar_one_or_none()
    if trip is None:
        raise ServiceError(404, "trip_not_found", "Trip not found")
    if trip.version != expected_version:
        raise ServiceError(
            412, "version_conflict", "Trip version is stale", current_version=trip.version
        )
    max_seq = (
        session.execute(
            select(Reading.seq)
            .where(Reading.trip_id == trip.id)
            .order_by(Reading.seq.desc())
            .limit(1)
        ).scalar_one_or_none()
        or 0
    )
    ok, code = can_finish(TripState(trip.state), final_seq, int(max_seq))
    if not ok:
        raise ServiceError(
            409,
            code,
            f"Cannot finish trip: {code} (max_stored_seq={max_seq})",
            current_version=trip.version,
        )
    before_v = trip.version
    trip.state = TripState.FINISHING.value
    trip.final_seq = final_seq
    trip.finishing_at = now
    trip.version = before_v + 1
    record_audit(
        session,
        actor_class="user",
        actor_ref=actor_alias(str(actor_user_id)),
        action="trip_finishing",
        entity_type="trip",
        entity_id=str(trip.id),
        before_version=before_v,
        after_version=trip.version,
        detail_note=f"final_seq={final_seq}",
        occurred_at=now,
    )
    session.flush()
    return trip


def complete_trip(
    session: Session,
    *,
    trip_id: uuid.UUID,
    expected_version: int,
    actor_user_id: uuid.UUID,
    as_exception: bool = False,
    reason: str | None = None,
) -> Trip:
    now = db_now(session)
    trip = session.execute(
        select(Trip).where(Trip.id == trip_id).with_for_update().execution_options(populate_existing=True)
    ).scalar_one_or_none()
    if trip is None:
        raise ServiceError(404, "trip_not_found", "Trip not found")
    if trip.version != expected_version:
        raise ServiceError(
            412, "version_conflict", "Trip version is stale", current_version=trip.version
        )
    cursor = session.execute(
        select(RuleCursor).where(RuleCursor.trip_id == trip.id).with_for_update()
    ).scalar_one_or_none()
    through_seq = int(cursor.through_seq) if cursor else 0

    open_gaps = (
        session.execute(
            select(Gap.id).where(Gap.trip_id == trip.id, Gap.resolved_at.is_(None))
        )
        .scalars()
        .all()
    )
    open_incidents = (
        session.execute(
            select(Incident.id).where(Incident.trip_id == trip.id, Incident.closed_at.is_(None))
        )
        .scalars()
        .all()
    )
    ok, code = can_complete(
        state=TripState(trip.state),
        through_seq=through_seq,
        final_seq=trip.final_seq,
        open_gap_count=len(open_gaps),
        open_incident_count=len(open_incidents),
        as_exception=as_exception,
        reason=reason,
    )
    if not ok:
        raise ServiceError(
            409,
            code,
            f"Completion blocked: {code}",
            current_version=trip.version,
        )

    before_v = trip.version
    trip.state = TripState.COMPLETED.value
    trip.completed_at = now
    if as_exception:
        trip.incomplete = True
    trip.completion_reason = (reason or "All checks passed").strip()
    trip.version = before_v + 1
    record_audit(
        session,
        actor_class="user",
        actor_ref=actor_alias(str(actor_user_id)),
        action="trip_completed_exception" if as_exception else "trip_completed",
        entity_type="trip",
        entity_id=str(trip.id),
        before_version=before_v,
        after_version=trip.version,
        reason_code="exception" if as_exception else "clean",
        detail_note=trip.completion_reason,
        occurred_at=now,
    )
    session.flush()
    return trip


def accept_reading(
    session: Session,
    *,
    device: Device,
    schema: int,
    trip_id: uuid.UUID,
    seq: int,
    observed_at: dt.datetime,
    temp_mc: int,
    trace_id: str | None = None,
    now_override: dt.datetime | None = None,
) -> AcceptResult:
    """Validate and atomically commit a device reading + durable outbox work item."""
    now = now_override or db_now(session)
    if device.disabled_at is not None:
        raise ServiceError(403, "device_disabled", "Device credential is disabled")
    if schema != 1:
        raise ServiceError(422, "unsupported_schema", "Only schema version 1 is supported")
    if seq <= 0 or seq > (2**63 - 1):
        raise ServiceError(422, "invalid_seq", "seq must be a positive 64-bit integer")
    if temp_mc < -50000 or temp_mc > 80000:
        raise ServiceError(422, "temp_out_of_bounds", "temp_mc must be between -50000 and 80000")

    if observed_at.tzinfo is None:
        raise ServiceError(422, "timezone_required", "observed_at must be UTC with timezone")
    obs_utc = observed_at.astimezone(dt.UTC)

    trip = session.execute(
        select(Trip).where(Trip.id == trip_id).with_for_update().execution_options(populate_existing=True)
    ).scalar_one_or_none()
    # Avoid disclosing whether another device owns a trip
    if trip is None or trip.device_id != device.id:
        raise ServiceError(404, "trip_not_assigned", "Trip is not assigned to this device")

    digest = reading_payload_digest(
        schema=schema,
        trip_id=str(trip.id),
        device_id=str(device.id),
        seq=seq,
        observed_at=obs_utc,
        temp_mc=temp_mc,
    )

    # Check existing sequence FIRST so exact duplicate receipts always replay safely
    existing = session.execute(
        select(Reading).where(Reading.trip_id == trip.id, Reading.seq == seq)
    ).scalar_one_or_none()
    if existing is not None:
        if existing.payload_digest == digest:
            return AcceptResult(
                http_status=200,
                receipt_id=existing.receipt_id,
                seq=existing.seq,
                status="duplicate",
                trace_id=existing.trace_id,
                reading_id=existing.id,
            )
        record_audit(
            session,
            actor_class="device",
            actor_ref=device.device_ref,
            action="reading_conflict",
            entity_type="trip",
            entity_id=str(trip.id),
            reason_code="payload_mismatch",
            detail_note=f"seq={seq}",
            trace_id=existing.trace_id,
            occurred_at=now,
        )
        session.flush()
        raise ServiceError(
            409,
            "sequence_payload_conflict",
            "Same sequence already stored with different payload",
        )

    ok, code = can_accept_reading(TripState(trip.state), seq, trip.final_seq)
    if not ok:
        raise ServiceError(409, code, f"Trip cannot accept reading: {code}")

    if obs_utc > now + dt.timedelta(seconds=60):
        raise ServiceError(422, "future_timestamp", "observed_at is more than 60s ahead of server time")
    if trip.started_at is not None:
        started_utc = (
            trip.started_at.replace(tzinfo=dt.UTC)
            if trip.started_at.tzinfo is None
            else trip.started_at.astimezone(dt.UTC)
        )
        if obs_utc < started_utc - dt.timedelta(seconds=1):
            raise ServiceError(422, "before_dispatch", "observed_at precedes trip dispatch time")

    actual_trace = trace_id or generate_trace_id()
    reading_id = uuid.uuid4()
    receipt_id = uuid.uuid4()

    reading = Reading(
        id=reading_id,
        trip_id=trip.id,
        device_id=device.id,
        seq=seq,
        temp_mc=temp_mc,
        observed_at=obs_utc,
        received_at=now,
        payload_digest=digest,
        trace_id=actual_trace,
        receipt_id=receipt_id,
        ready_at=None,
        processed_at=None,
        disposition="accepted",
    )
    session.add(reading)

    outbox = WorkOutbox(
        id=uuid.uuid4(),
        message_id=uuid.uuid4(),
        reading_id=reading_id,
        purpose="evaluate",
        schema_version=1,
        routing_key="reading.accepted.v1",
        trace_id=actual_trace,
        attempts=0,
        due_at=now,
    )
    session.add(outbox)

    # Update device contact and trip latest observed (monotonic max)
    device.last_contact_at = now
    trip.last_received_at = now
    if trip.last_observed_at is None or obs_utc >= trip.last_observed_at.astimezone(dt.UTC):
        trip.last_observed_at = obs_utc
        trip.last_sample_temp_mc = temp_mc
        trip.last_sample_seq = seq

    # Recover any open contact incident immediately on valid upload
    contact_inc = session.execute(
        select(Incident)
        .where(
            Incident.trip_id == trip.id,
            Incident.kind == "contact",
            Incident.closed_at.is_(None),
            Incident.recovered_at.is_(None),
        )
        .with_for_update()
    ).scalar_one_or_none()
    if contact_inc is not None:
        contact_inc.recovered_at = now
        contact_inc.version += 1
        session.add(
            IncidentEvent(
                incident_id=contact_inc.id,
                version=contact_inc.version,
                transition="contact_recovered",
                seq_from=seq,
                seq_to=seq,
                temp_mc=temp_mc,
                actor_class="device",
                actor_id=device.device_ref,
                reason="valid_upload_received",
                trace_id=actual_trace,
                occurred_at=now,
                recorded_at=now,
            )
        )

    session.flush()
    return AcceptResult(
        http_status=201,
        receipt_id=receipt_id,
        seq=seq,
        status="accepted",
        trace_id=actual_trace,
        reading_id=reading_id,
    )


def apply_decision(
    session: Session,
    *,
    trip: Trip,
    decision: RuleDecision,
    open_temp_incident: Incident | None,
    now: dt.datetime,
) -> Incident | None:
    """Persist one rule decision atomically with incident history and notification jobs."""
    if decision.kind == "temp_open":
        if open_temp_incident is not None:
            return open_temp_incident
        # Check if already recorded for this detected_seq (replay safety)
        started_at = decision.first_bad_observed_at or decision.observed_at
        inc = Incident(
            trip_id=trip.id,
            kind="temperature",
            direction=decision.direction,
            first_bad_seq=decision.first_bad_seq,
            detected_seq=decision.seq,
            peak_mc=decision.temp_mc,
            min_mc=decision.temp_mc,
            latest_seq=decision.seq,
            latest_temp_mc=decision.temp_mc,
            started_at=started_at,
            detected_at=now,
            trace_id=decision.trace_id,
            version=1,
        )
        session.add(inc)
        session.flush()
        session.add(
            IncidentEvent(
                incident_id=inc.id,
                version=1,
                transition=f"temp_{decision.direction}_open",
                seq_from=decision.first_bad_seq,
                seq_to=decision.seq,
                temp_mc=decision.temp_mc,
                actor_class="system",
                actor_id="rules_worker",
                reason="three_consecutive_out_of_range",
                trace_id=decision.trace_id,
                occurred_at=decision.observed_at,
                recorded_at=now,
            )
        )
        # Flag delayed_history if observation is older than 2 minutes when processed
        delayed_history = (now - decision.observed_at.astimezone(dt.UTC)).total_seconds() > 120
        _enqueue_initial_incident_jobs(
            session,
            trip=trip,
            incident=inc,
            action="initial",
            now=now,
            delayed_history=delayed_history,
        )
        return inc

    if open_temp_incident is None:
        return None

    if decision.kind in ("temp_extend", "temp_direction_change", "temp_recovery_cleared"):
        if decision.temp_mc is not None:
            open_temp_incident.peak_mc = (
                decision.temp_mc
                if open_temp_incident.peak_mc is None
                else max(open_temp_incident.peak_mc, decision.temp_mc)
            )
            open_temp_incident.min_mc = (
                decision.temp_mc
                if open_temp_incident.min_mc is None
                else min(open_temp_incident.min_mc, decision.temp_mc)
            )
            open_temp_incident.latest_temp_mc = decision.temp_mc
        open_temp_incident.latest_seq = decision.seq
        if decision.direction:
            open_temp_incident.direction = decision.direction
        if decision.kind == "temp_recovery_cleared":
            open_temp_incident.recovered_at = None
            open_temp_incident.recovered_seq = None
        open_temp_incident.version += 1
        session.add(
            IncidentEvent(
                incident_id=open_temp_incident.id,
                version=open_temp_incident.version,
                transition=decision.kind,
                seq_from=decision.seq,
                seq_to=decision.seq,
                temp_mc=decision.temp_mc,
                actor_class="system",
                actor_id="rules_worker",
                reason=decision.note or None,
                trace_id=decision.trace_id,
                occurred_at=decision.observed_at,
                recorded_at=now,
            )
        )
        return open_temp_incident

    if decision.kind == "temp_recover":
        open_temp_incident.recovered_at = decision.observed_at
        open_temp_incident.recovered_seq = decision.seq
        open_temp_incident.latest_seq = decision.seq
        open_temp_incident.latest_temp_mc = decision.temp_mc
        open_temp_incident.version += 1
        session.add(
            IncidentEvent(
                incident_id=open_temp_incident.id,
                version=open_temp_incident.version,
                transition="temp_recovered",
                seq_from=decision.seq,
                seq_to=decision.seq,
                temp_mc=decision.temp_mc,
                actor_class="system",
                actor_id="rules_worker",
                reason="two_consecutive_in_range",
                trace_id=decision.trace_id,
                occurred_at=decision.observed_at,
                recorded_at=now,
            )
        )
        return open_temp_incident

    return open_temp_incident


def drain_ready(
    session: Session,
    *,
    trip_id: uuid.UUID,
    cap: int = 100,
    now_override: dt.datetime | None = None,
) -> tuple[int, list[RuleDecision]]:
    """Lock trip -> cursor -> open temp incident; evaluate contiguous ready readings."""
    now = now_override or db_now(session)

    # Lock order: trip -> cursor -> incident(s) by id
    trip = session.execute(
        select(Trip).where(Trip.id == trip_id).with_for_update().execution_options(populate_existing=True)
    ).scalar_one()

    cursor = session.execute(
        select(RuleCursor).where(RuleCursor.trip_id == trip.id).with_for_update()
    ).scalar_one_or_none()
    if cursor is None:
        cursor = RuleCursor(trip_id=trip.id, through_seq=0, updated_at=now)
        session.add(cursor)
        session.flush()

    # Check for late arrivals belonging to an already skipped gap
    skipped_gaps = (
        session.execute(
            select(Gap).where(
                Gap.trip_id == trip.id,
                Gap.resolution == "skipped",
            )
        )
        .scalars()
        .all()
    )
    if skipped_gaps:
        late_candidates = (
            session.execute(
                select(Reading)
                .where(
                    Reading.trip_id == trip.id,
                    Reading.ready_at.is_not(None),
                    Reading.processed_at.is_(None),
                    Reading.seq <= cursor.through_seq,
                )
                .with_for_update()
            )
            .scalars()
            .all()
        )
        for lr in late_candidates:
            matching_gap = next(
                (g for g in skipped_gaps if g.from_seq <= lr.seq <= g.to_seq), None
            )
            lr.processed_at = now
            lr.disposition = "late_after_skip"
            if matching_gap is not None:
                matching_gap.late_evidence_after_skip = True
            record_audit(
                session,
                actor_class="system",
                actor_ref="rules_worker",
                action="late_reading_after_skip",
                entity_type="reading",
                entity_id=str(lr.id),
                reason_code="late_after_skip",
                detail_note=f"seq={lr.seq}",
                trace_id=lr.trace_id,
                occurred_at=now,
            )

    open_inc = session.execute(
        select(Incident)
        .where(
            Incident.trip_id == trip.id,
            Incident.kind == "temperature",
            Incident.closed_at.is_(None),
        )
        .order_by(Incident.id)
        .with_for_update()
    ).scalar_one_or_none()

    # Resolve any open gap rows whose missing sequence range is now completely filled or behind cursor
    open_gaps = (
        session.execute(
            select(Gap)
            .where(Gap.trip_id == trip.id, Gap.resolved_at.is_(None))
            .with_for_update()
        )
        .scalars()
        .all()
    )

    state = CursorState(
        through_seq=int(cursor.through_seq),
        high_streak=int(cursor.high_streak),
        low_streak=int(cursor.low_streak),
        recovery_streak=int(cursor.recovery_streak),
        first_bad_seq=int(cursor.first_bad_seq) if cursor.first_bad_seq is not None else None,
        first_bad_observed_at=(
            cursor.first_bad_observed_at.astimezone(dt.UTC)
            if cursor.first_bad_observed_at is not None
            else None
        ),
        prev_observed_at=(
            cursor.prev_observed_at.astimezone(dt.UTC)
            if cursor.prev_observed_at is not None
            else None
        ),
        has_open_temp_incident=open_inc is not None,
        open_incident_direction=open_inc.direction if open_inc else None,
        open_incident_recovered=(open_inc.recovered_at is not None) if open_inc else False,
        open_incident_peak_mc=open_inc.peak_mc if open_inc else None,
        open_incident_min_mc=open_inc.min_mc if open_inc else None,
    )
    policy = Policy(
        low_mc=trip.low_mc,
        high_mc=trip.high_mc,
        interval_seconds=trip.interval_seconds,
    )

    ready_rows = (
        session.execute(
            select(Reading)
            .where(
                Reading.trip_id == trip.id,
                Reading.ready_at.is_not(None),
                Reading.processed_at.is_(None),
                Reading.seq > state.through_seq,
            )
            .order_by(Reading.seq.asc())
            .limit(cap)
            .with_for_update()
        )
        .scalars()
        .all()
    )

    processed = 0
    emitted: list[RuleDecision] = []
    for row in ready_rows:
        if row.seq != state.through_seq + 1:
            break
        sample = SampleInput(
            seq=int(row.seq),
            observed_at=row.observed_at.astimezone(dt.UTC),
            temp_mc=int(row.temp_mc),
            trace_id=row.trace_id,
            reading_id=str(row.id),
        )
        state, step_decisions = evaluate_sample(state, sample, policy)
        for dec in step_decisions:
            open_inc = apply_decision(
                session,
                trip=trip,
                decision=dec,
                open_temp_incident=open_inc,
                now=now,
            )
            emitted.append(dec)
        code = "reading_evaluated"
        if step_decisions:
            decision = step_decisions[-1]
            code = (
                f"temp_{decision.direction}_open"
                if decision.kind == "temp_open"
                else decision.kind
            )
        enqueue(
            session, "rules", "log",
            trace_id=row.trace_id,
            level="warning" if code.endswith("_open") else "info",
            category="availability",
            code=code,
        )
        row.processed_at = now
        row.disposition = "evaluated"
        processed += 1

    if processed > 0:
        cursor.through_seq = state.through_seq
        cursor.high_streak = state.high_streak
        cursor.low_streak = state.low_streak
        cursor.recovery_streak = state.recovery_streak
        cursor.first_bad_seq = state.first_bad_seq
        cursor.first_bad_observed_at = state.first_bad_observed_at
        cursor.prev_observed_at = state.prev_observed_at
        cursor.updated_at = now

        # Close open gaps now passed by the cursor
        for gap in open_gaps:
            if gap.to_seq <= cursor.through_seq:
                gap.resolved_at = now
                gap.resolution = "filled"
                record_audit(
                    session,
                    actor_class="system",
                    actor_ref="rules_worker",
                    action="gap_filled",
                    entity_type="gap",
                    entity_id=str(gap.id),
                    detail_note=f"seqs={gap.from_seq}-{gap.to_seq}",
                    occurred_at=now,
                )

    session.flush()

    # Check if next contiguous row is already ready (capped batch continuation)
    if processed == cap:
        next_ready = session.execute(
            select(Reading).where(
                Reading.trip_id == trip.id,
                Reading.seq == state.through_seq + 1,
                Reading.ready_at.is_not(None),
                Reading.processed_at.is_(None),
            )
        ).scalar_one_or_none()
        if next_ready is not None:
            existing_cont = session.execute(
                select(WorkOutbox).where(
                    WorkOutbox.reading_id == next_ready.id,
                    WorkOutbox.purpose == "continue",
                )
            ).scalar_one_or_none()
            if existing_cont is None:
                session.add(
                    WorkOutbox(
                        id=uuid.uuid4(),
                        message_id=uuid.uuid4(),
                        reading_id=next_ready.id,
                        purpose="continue",
                        schema_version=1,
                        routing_key="reading.accepted.v1",
                        trace_id=next_ready.trace_id,
                        attempts=0,
                        due_at=now,
                    )
                )
                session.flush()

    return processed, emitted


def acknowledge_incident(
    session: Session,
    *,
    incident_id: uuid.UUID,
    expected_version: int,
    actor_user_id: uuid.UUID,
    note: str | None = None,
    now_override: dt.datetime | None = None,
) -> Incident:
    now = now_override or db_now(session)
    inc = session.execute(
        select(Incident).where(Incident.id == incident_id).with_for_update().execution_options(populate_existing=True)
    ).scalar_one_or_none()
    if inc is None:
        raise ServiceError(404, "incident_not_found", "Incident not found")
    if inc.version != expected_version:
        raise ServiceError(
            412,
            "version_conflict",
            "Incident was updated by another user; reload before retrying",
            current_version=inc.version,
        )
    if inc.closed_at is not None:
        raise ServiceError(
            409, "incident_closed", "Incident is already closed", current_version=inc.version
        )
    if inc.acknowledged_at is not None:
        raise ServiceError(
            409,
            "already_acknowledged",
            "Incident is already acknowledged",
            current_version=inc.version,
        )
    before_v = inc.version
    inc.acknowledged_at = now
    inc.owner_id = actor_user_id
    inc.version = before_v + 1
    session.add(
        IncidentEvent(
            incident_id=inc.id,
            version=inc.version,
            transition="acknowledged",
            seq_from=inc.latest_seq,
            seq_to=inc.latest_seq,
            temp_mc=inc.latest_temp_mc,
            actor_class="user",
            actor_id=str(actor_user_id),
            reason=(note or "").strip() or None,
            trace_id=inc.trace_id,
            occurred_at=now,
            recorded_at=now,
        )
    )
    record_audit(
        session,
        actor_class="user",
        actor_ref=actor_alias(str(actor_user_id)),
        action="incident_acknowledged",
        entity_type="incident",
        entity_id=str(inc.id),
        before_version=before_v,
        after_version=inc.version,
        trace_id=inc.trace_id,
        occurred_at=now,
    )
    session.flush()
    return inc


def close_incident(
    session: Session,
    *,
    incident_id: uuid.UUID,
    expected_version: int,
    actor_user_id: uuid.UUID,
    reason: str,
    now_override: dt.datetime | None = None,
) -> Incident:
    now = now_override or db_now(session)
    clean_reason = reason.strip()
    if not (10 <= len(clean_reason) <= 500):
        raise ServiceError(
            422, "invalid_reason", "Closure reason must be 10 to 500 characters"
        )
    inc = session.execute(
        select(Incident).where(Incident.id == incident_id).with_for_update().execution_options(populate_existing=True)
    ).scalar_one_or_none()
    if inc is None:
        raise ServiceError(404, "incident_not_found", "Incident not found")
    if inc.version != expected_version:
        raise ServiceError(
            412,
            "version_conflict",
            "Incident version is stale; reload before retrying",
            current_version=inc.version,
        )
    if inc.closed_at is not None:
        raise ServiceError(
            409, "incident_closed", "Incident is already closed", current_version=inc.version
        )
    if inc.owner_id is None or inc.acknowledged_at is None:
        raise ServiceError(
            409,
            "acknowledgement_required",
            "Incident must be acknowledged before closure",
            current_version=inc.version,
        )
    if inc.recovered_at is None:
        raise ServiceError(
            409,
            "recovery_required",
            "Incident must have recorded recovery evidence before closure",
            current_version=inc.version,
        )
    before_v = inc.version
    inc.closed_at = now
    inc.closed_by = actor_user_id
    inc.close_reason = clean_reason
    inc.version = before_v + 1
    session.add(
        IncidentEvent(
            incident_id=inc.id,
            version=inc.version,
            transition="closed",
            seq_from=inc.recovered_seq,
            seq_to=inc.recovered_seq,
            temp_mc=inc.latest_temp_mc,
            actor_class="user",
            actor_id=str(actor_user_id),
            reason=clean_reason,
            trace_id=inc.trace_id,
            occurred_at=now,
            recorded_at=now,
        )
    )
    record_audit(
        session,
        actor_class="user",
        actor_ref=actor_alias(str(actor_user_id)),
        action="incident_closed",
        entity_type="incident",
        entity_id=str(inc.id),
        before_version=before_v,
        after_version=inc.version,
        reason_code="closed",
        detail_note=clean_reason,
        trace_id=inc.trace_id,
        occurred_at=now,
    )
    session.flush()
    return inc


def skip_gap(
    session: Session,
    *,
    gap_id: uuid.UUID,
    actor_user_id: uuid.UUID,
    reason: str,
    now_override: dt.datetime | None = None,
) -> Gap:
    """Irreversible supervisor decision to skip a missing sequence interval."""
    now = now_override or db_now(session)
    clean_reason = reason.strip()
    if not (10 <= len(clean_reason) <= 500):
        raise ServiceError(422, "invalid_reason", "Skip reason must be 10 to 500 characters")

    gap_lookup = session.execute(select(Gap).where(Gap.id == gap_id)).scalar_one_or_none()
    if gap_lookup is None:
        raise ServiceError(404, "gap_not_found", "Gap not found")

    # Lock in canonical order: trip -> cursor -> gap
    trip = session.execute(
        select(Trip).where(Trip.id == gap_lookup.trip_id).with_for_update()
    ).scalar_one()
    cursor = session.execute(
        select(RuleCursor).where(RuleCursor.trip_id == trip.id).with_for_update()
    ).scalar_one()
    gap = session.execute(
        select(Gap).where(Gap.id == gap_id).with_for_update().execution_options(populate_existing=True)
    ).scalar_one()

    if gap.resolved_at is not None:
        raise ServiceError(409, "gap_already_resolved", "Gap has already been resolved")
    if gap.from_seq != int(cursor.through_seq) + 1:
        raise ServiceError(
            409,
            "gap_not_at_cursor",
            f"Can only skip prefix starting at {cursor.through_seq + 1}",
        )

    state = CursorState(
        through_seq=int(cursor.through_seq),
        high_streak=int(cursor.high_streak),
        low_streak=int(cursor.low_streak),
        recovery_streak=int(cursor.recovery_streak),
        first_bad_seq=int(cursor.first_bad_seq) if cursor.first_bad_seq is not None else None,
        first_bad_observed_at=cursor.first_bad_observed_at,
        prev_observed_at=cursor.prev_observed_at,
    )
    next_state, _ = reset_streaks_for_skip(state, int(gap.to_seq), now)
    cursor.through_seq = next_state.through_seq
    cursor.high_streak = 0
    cursor.low_streak = 0
    cursor.recovery_streak = 0
    cursor.first_bad_seq = None
    cursor.first_bad_observed_at = None
    cursor.prev_observed_at = None
    cursor.updated_at = now

    gap.resolved_at = now
    gap.resolution = "skipped"
    gap.actor_id = actor_user_id
    gap.reason = clean_reason

    trip.incomplete = True
    trip.version += 1

    record_audit(
        session,
        actor_class="user",
        actor_ref=actor_alias(str(actor_user_id)),
        action="gap_skipped",
        entity_type="gap",
        entity_id=str(gap.id),
        reason_code="supervisor_skip",
        detail_note=f"seqs={gap.from_seq}-{gap.to_seq}: {clean_reason}",
        occurred_at=now,
    )
    session.flush()

    # Drain any ready readings immediately following the skipped interval
    drain_ready(session, trip_id=trip.id, now_override=now)
    return gap


def trip_effective_contact_time(
    trip: Trip, device: Device | None
) -> dt.datetime | None:
    """Bound contact time below by the current trip's dispatch time (Issue 04)."""
    if trip.started_at is None:
        return device.last_contact_at.astimezone(dt.UTC) if device and device.last_contact_at else None
    started_utc = (
        trip.started_at.replace(tzinfo=dt.UTC)
        if trip.started_at.tzinfo is None
        else trip.started_at.astimezone(dt.UTC)
    )
    if device is None or device.last_contact_at is None:
        return started_utc
    last_utc = (
        device.last_contact_at.replace(tzinfo=dt.UTC)
        if device.last_contact_at.tzinfo is None
        else device.last_contact_at.astimezone(dt.UTC)
    )
    return max(last_utc, started_utc)


def missing_ranges_for_trip(
    session: Session, trip_id: uuid.UUID, final_seq: int | None = None
) -> list[dict[str, int]]:
    """Compute missing sequence intervals from 1 through max(received, final_seq)."""
    seqs = (
        session.execute(
            select(Reading.seq)
            .where(Reading.trip_id == trip_id)
            .order_by(Reading.seq.asc())
        )
        .scalars()
        .all()
    )
    ranges: list[dict[str, int]] = []
    expected = 1
    for s in seqs:
        s_int = int(s)
        if s_int > expected:
            ranges.append({"from_seq": expected, "to_seq": s_int - 1})
        expected = s_int + 1
    if final_seq is not None and final_seq >= expected:
        ranges.append({"from_seq": expected, "to_seq": int(final_seq)})
    return ranges


def highest_contiguous_received_seq(session: Session, trip_id: uuid.UUID) -> int:
    seqs = (
        session.execute(
            select(Reading.seq)
            .where(Reading.trip_id == trip_id)
            .order_by(Reading.seq.asc())
        )
        .scalars()
        .all()
    )
    contig = 0
    for s in seqs:
        if int(s) == contig + 1:
            contig += 1
        elif int(s) > contig + 1:
            break
    return contig
