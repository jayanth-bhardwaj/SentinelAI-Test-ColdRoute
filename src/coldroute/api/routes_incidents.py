"""Incident listing, detail, acknowledgement, closure, and gap skip routes."""

from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from coldroute.api.deps import (
    AuthContext,
    check_idempotent_replay,
    get_db,
    parse_if_match,
    raise_service_http,
    require_csrf,
    require_idempotency_key,
    require_user,
    set_etag,
    store_idempotent_receipt,
)
from coldroute.api.schemas import AckIncidentRequest, CloseIncidentRequest, SkipGapRequest
from coldroute.domain.transitions import derive_incident_status
from coldroute.security import actor_alias, normalize_utc_iso
from coldroute.storage.models import (
    Depot,
    Gap,
    Incident,
    IncidentEvent,
    NotificationJob,
    Trip,
    User,
)
from coldroute.storage.services import (
    ServiceError,
    acknowledge_incident,
    close_incident,
    record_audit,
    skip_gap,
)

router = APIRouter(prefix="/v1", tags=["incidents"])


def _serialize_incident(db: Session, inc: Incident, trip: Trip) -> dict[str, Any]:
    owner = db.get(User, inc.owner_id) if inc.owner_id else None
    depot = db.get(Depot, trip.origin_depot_id)
    return {
        "id": str(inc.id),
        "trip_id": str(trip.id),
        "trip_reference": trip.reference,
        "origin_depot_id": str(trip.origin_depot_id),
        "origin_code": depot.code if depot else "",
        "kind": inc.kind,
        "direction": inc.direction,
        "status": derive_incident_status(
            acknowledged_at=inc.acknowledged_at,
            recovered_at=inc.recovered_at,
            closed_at=inc.closed_at,
            escalated_at=inc.escalated_at,
        ),
        "first_bad_seq": inc.first_bad_seq,
        "detected_seq": inc.detected_seq,
        "peak_mc": inc.peak_mc,
        "min_mc": inc.min_mc,
        "latest_seq": inc.latest_seq,
        "latest_temp_mc": inc.latest_temp_mc,
        "started_at": normalize_utc_iso(inc.started_at),
        "detected_at": normalize_utc_iso(inc.detected_at),
        "acknowledged_at": normalize_utc_iso(inc.acknowledged_at) if inc.acknowledged_at else None,
        "owner_id": str(inc.owner_id) if inc.owner_id else None,
        "owner_login": owner.login if owner else None,
        "recovered_at": normalize_utc_iso(inc.recovered_at) if inc.recovered_at else None,
        "recovered_seq": inc.recovered_seq,
        "escalated_at": normalize_utc_iso(inc.escalated_at) if inc.escalated_at else None,
        "closed_at": normalize_utc_iso(inc.closed_at) if inc.closed_at else None,
        "close_reason": inc.close_reason,
        "trace_id": inc.trace_id,
        "version": inc.version,
    }


def _load_authorized_incident(
    db: Session, auth: AuthContext, incident_id: uuid.UUID
) -> tuple[Incident, Trip]:
    if not auth.has_any_operational_role():
        raise HTTPException(
            status_code=403,
            detail={"code": "operational_role_required", "message": "Operational depot role required"},
        )
    inc = db.get(Incident, incident_id)
    if inc is None:
        raise HTTPException(status_code=404, detail={"code": "incident_not_found", "message": "Incident not found"})
    trip = db.get(Trip, inc.trip_id)
    if trip is None or trip.origin_depot_id not in auth.roles_by_depot:
        raise HTTPException(status_code=404, detail={"code": "incident_not_found", "message": "Incident not found"})
    return inc, trip


@router.get("/incidents")
def list_incidents(
    depot: str | None = Query(default=None),
    kind: str | None = Query(default=None),
    open_only: bool = Query(default=False),
    owner_me: bool = Query(default=False),
    auth: AuthContext = Depends(require_user),
    db: Session = Depends(get_db),
) -> dict:
    if not auth.has_any_operational_role():
        raise HTTPException(
            status_code=403,
            detail={"code": "operational_role_required", "message": "Operational depot role required"},
        )
    stmt = (
        select(Incident, Trip)
        .join(Trip, Trip.id == Incident.trip_id)
        .where(Trip.origin_depot_id.in_(list(auth.roles_by_depot.keys())))
    )
    if depot:
        d = db.execute(select(Depot).where(Depot.code == depot.upper())).scalar_one_or_none()
        if d is None or d.id not in auth.roles_by_depot:
            return {"items": []}
        stmt = stmt.where(Trip.origin_depot_id == d.id)
    if kind:
        stmt = stmt.where(Incident.kind == kind)
    if open_only:
        stmt = stmt.where(Incident.closed_at.is_(None))
    if owner_me:
        stmt = stmt.where(Incident.owner_id == auth.user.id)

    rows = db.execute(stmt.order_by(Incident.detected_at.asc())).all()
    return {"items": [_serialize_incident(db, inc, trip) for inc, trip in rows]}


@router.get("/incidents/{incident_id}")
def get_incident(
    incident_id: uuid.UUID,
    response: Response,
    auth: AuthContext = Depends(require_user),
    db: Session = Depends(get_db),
) -> dict:
    inc, trip = _load_authorized_incident(db, auth, incident_id)
    data = _serialize_incident(db, inc, trip)
    events = (
        db.execute(
            select(IncidentEvent)
            .where(IncidentEvent.incident_id == inc.id)
            .order_by(IncidentEvent.version.asc())
        )
        .scalars()
        .all()
    )
    jobs = (
        db.execute(
            select(NotificationJob)
            .where(NotificationJob.incident_id == inc.id)
            .order_by(NotificationJob.created_at.asc())
        )
        .scalars()
        .all()
    )
    data["events"] = [
        {
            "id": str(ev.id),
            "version": ev.version,
            "transition": ev.transition,
            "seq_from": ev.seq_from,
            "seq_to": ev.seq_to,
            "temp_mc": ev.temp_mc,
            "actor_class": ev.actor_class,
            "actor_ref": actor_alias(ev.actor_id) if ev.actor_class == "user" and ev.actor_id else ev.actor_id,
            "reason": ev.reason,
            "trace_id": ev.trace_id,
            "occurred_at": normalize_utc_iso(ev.occurred_at),
            "recorded_at": normalize_utc_iso(ev.recorded_at),
        }
        for ev in events
    ]
    data["notifications"] = [
        {
            "id": str(j.id),
            "action": j.action,
            "recipient_email": j.recipient_email,
            "status": j.status,
            "attempts": j.attempts,
            "delayed_history": j.delayed_history,
            "message_id_header": j.message_id_header,
            "sent_at": normalize_utc_iso(j.sent_at) if j.sent_at else None,
            "last_error_code": j.last_error_code,
            "cancel_reason": j.cancel_reason,
        }
        for j in jobs
    ]
    set_etag(response, inc.version)
    return data


@router.post("/incidents/{incident_id}/ack")
def ack_incident(
    incident_id: uuid.UUID,
    body: AckIncidentRequest,
    response: Response,
    auth: AuthContext = Depends(require_csrf),
    idem_key: str = Depends(require_idempotency_key),
    if_match: str | None = Header(default=None, alias="If-Match"),
    db: Session = Depends(get_db),
) -> Any:
    inc, trip = _load_authorized_incident(db, auth, incident_id)
    if not auth.has_role_on_depot(trip.origin_depot_id, {"dispatcher", "supervisor"}):
        record_audit(
            db,
            actor_class="user",
            actor_ref=actor_alias(str(auth.user.id)),
            action="access_denied",
            entity_type="incident",
            entity_id=str(inc.id),
            reason_code="ack_forbidden",
        )
        db.commit()
        raise HTTPException(status_code=403, detail={"code": "forbidden", "message": "Dispatcher or supervisor required"})

    digest, replay = check_idempotent_replay(
        db,
        actor_key=f"user:{auth.user.id}",
        operation=f"incident_ack:{incident_id}",
        idempotency_key=idem_key,
        payload=body.model_dump(mode="json"),
    )
    if replay is not None:
        resp = JSONResponse(status_code=replay.http_status, content=replay.response_body)
        if "version" in replay.response_body:
            resp.headers["ETag"] = f'"{replay.response_body["version"]}"'
        return resp

    expected_version = parse_if_match(if_match)
    try:
        updated = acknowledge_incident(
            db,
            incident_id=inc.id,
            expected_version=expected_version,
            actor_user_id=auth.user.id,
            note=body.note,
        )
    except ServiceError as exc:
        raise raise_service_http(exc) from exc

    serialized = _serialize_incident(db, updated, trip)
    store_idempotent_receipt(
        db,
        actor_key=f"user:{auth.user.id}",
        operation=f"incident_ack:{incident_id}",
        idempotency_key=idem_key,
        request_digest=digest,
        http_status=200,
        response_body=serialized,
    )
    set_etag(response, updated.version)
    return serialized


@router.post("/incidents/{incident_id}/close")
def close_incident_route(
    incident_id: uuid.UUID,
    body: CloseIncidentRequest,
    response: Response,
    auth: AuthContext = Depends(require_csrf),
    idem_key: str = Depends(require_idempotency_key),
    if_match: str | None = Header(default=None, alias="If-Match"),
    db: Session = Depends(get_db),
) -> Any:
    inc, trip = _load_authorized_incident(db, auth, incident_id)
    if not auth.has_role_on_depot(trip.origin_depot_id, {"supervisor"}):
        record_audit(
            db,
            actor_class="user",
            actor_ref=actor_alias(str(auth.user.id)),
            action="access_denied",
            entity_type="incident",
            entity_id=str(inc.id),
            reason_code="close_forbidden",
        )
        db.commit()
        raise HTTPException(
            status_code=403,
            detail={"code": "supervisor_required", "message": "Only a supervisor may close an incident"},
        )

    digest, replay = check_idempotent_replay(
        db,
        actor_key=f"user:{auth.user.id}",
        operation=f"incident_close:{incident_id}",
        idempotency_key=idem_key,
        payload=body.model_dump(mode="json"),
    )
    if replay is not None:
        resp = JSONResponse(status_code=replay.http_status, content=replay.response_body)
        if "version" in replay.response_body:
            resp.headers["ETag"] = f'"{replay.response_body["version"]}"'
        return resp

    expected_version = parse_if_match(if_match)
    try:
        updated = close_incident(
            db,
            incident_id=inc.id,
            expected_version=expected_version,
            actor_user_id=auth.user.id,
            reason=body.reason,
        )
    except ServiceError as exc:
        raise raise_service_http(exc) from exc

    serialized = _serialize_incident(db, updated, trip)
    store_idempotent_receipt(
        db,
        actor_key=f"user:{auth.user.id}",
        operation=f"incident_close:{incident_id}",
        idempotency_key=idem_key,
        request_digest=digest,
        http_status=200,
        response_body=serialized,
    )
    set_etag(response, updated.version)
    return serialized


@router.post("/gaps/{gap_id}/skip")
def skip_gap_route(
    gap_id: uuid.UUID,
    body: SkipGapRequest,
    auth: AuthContext = Depends(require_csrf),
    idem_key: str = Depends(require_idempotency_key),
    db: Session = Depends(get_db),
) -> Any:
    if not auth.has_any_operational_role():
        raise HTTPException(status_code=403, detail={"code": "forbidden", "message": "Operational role required"})
    gap = db.get(Gap, gap_id)
    if gap is None:
        raise HTTPException(status_code=404, detail={"code": "gap_not_found", "message": "Gap not found"})
    trip = db.get(Trip, gap.trip_id)
    if trip is None or trip.origin_depot_id not in auth.roles_by_depot:
        raise HTTPException(status_code=404, detail={"code": "gap_not_found", "message": "Gap not found"})
    if not auth.has_role_on_depot(trip.origin_depot_id, {"supervisor"}):
        raise HTTPException(
            status_code=403,
            detail={"code": "supervisor_required", "message": "Only a supervisor may skip a missing sequence interval"},
        )

    digest, replay = check_idempotent_replay(
        db,
        actor_key=f"user:{auth.user.id}",
        operation=f"gap_skip:{gap_id}",
        idempotency_key=idem_key,
        payload=body.model_dump(mode="json"),
    )
    if replay is not None:
        return JSONResponse(status_code=replay.http_status, content=replay.response_body)

    try:
        updated = skip_gap(
            db,
            gap_id=gap.id,
            actor_user_id=auth.user.id,
            reason=body.reason,
        )
    except ServiceError as exc:
        raise raise_service_http(exc) from exc

    result = {
        "id": str(updated.id),
        "trip_id": str(updated.trip_id),
        "from_seq": updated.from_seq,
        "to_seq": updated.to_seq,
        "resolution": updated.resolution,
        "resolved_at": normalize_utc_iso(updated.resolved_at) if updated.resolved_at else None,
        "reason": updated.reason,
    }
    store_idempotent_receipt(
        db,
        actor_key=f"user:{auth.user.id}",
        operation=f"gap_skip:{gap_id}",
        idempotency_key=idem_key,
        request_digest=digest,
        http_status=200,
        response_body=result,
    )
    return result
