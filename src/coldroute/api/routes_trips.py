"""Trip management, readings, and safe CSV export routes."""

from __future__ import annotations

import csv
import datetime as dt
import io
import uuid
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response
from fastapi.responses import JSONResponse, StreamingResponse
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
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
from coldroute.api.schemas import (
    CancelTripRequest,
    CompleteTripRequest,
    CreateTripRequest,
    DispatchTripRequest,
    FinishTripRequest,
)
from coldroute.config import Settings, get_settings
from coldroute.security import actor_alias, normalize_utc_iso, safe_csv_cell
from coldroute.storage.db import db_now
from coldroute.storage.models import (
    Depot,
    Device,
    Gap,
    Incident,
    Reading,
    RuleCursor,
    Trip,
    Vehicle,
)
from coldroute.storage.services import (
    ServiceError,
    cancel_trip,
    complete_trip,
    dispatch_trip,
    finish_trip,
    missing_ranges_for_trip,
    record_audit,
    trip_effective_contact_time,
)

router = APIRouter(prefix="/v1", tags=["trips"])


def _contact_status(
    trip: Trip, device: Device | None, now: dt.datetime, settings: Settings
) -> tuple[str, int | None, int | None]:
    if trip.state not in ("active", "finishing"):
        return "inactive", None, None
    ref_time = trip_effective_contact_time(trip, device)
    contact_age = (
        max(0, int((now - ref_time.astimezone(dt.UTC)).total_seconds())) if ref_time else None
    )
    sample_age = (
        max(0, int((now - trip.last_observed_at.astimezone(dt.UTC)).total_seconds()))
        if trip.last_observed_at
        else None
    )
    if contact_age is not None and contact_age >= settings.contact_loss_seconds:
        return "offline", contact_age, sample_age
    if sample_age is not None and sample_age > settings.stale_sample_seconds:
        return "stale", contact_age, sample_age
    if contact_age is None:
        return "waiting", None, None
    return "online", contact_age, sample_age


def _serialize_trip(
    db: Session,
    trip: Trip,
    now: dt.datetime,
    settings: Settings,
    *,
    depots: dict[uuid.UUID, Depot] | None = None,
    vehicles: dict[uuid.UUID, Vehicle] | None = None,
    devices: dict[uuid.UUID, Device] | None = None,
) -> dict[str, Any]:
    origin = (depots or {}).get(trip.origin_depot_id) or db.get(Depot, trip.origin_depot_id)
    dest = (depots or {}).get(trip.destination_depot_id) or db.get(Depot, trip.destination_depot_id)
    vehicle = (vehicles or {}).get(trip.vehicle_id) or db.get(Vehicle, trip.vehicle_id)
    device = (
        ((devices or {}).get(trip.device_id) or db.get(Device, trip.device_id))
        if trip.device_id
        else None
    )
    cursor = db.get(RuleCursor, trip.id)
    open_incidents = (
        db.execute(
            select(Incident)
            .where(Incident.trip_id == trip.id, Incident.closed_at.is_(None))
            .order_by(Incident.detected_at.asc())
        )
        .scalars()
        .all()
    )
    open_gaps = (
        db.execute(select(Gap).where(Gap.trip_id == trip.id, Gap.resolved_at.is_(None)))
        .scalars()
        .all()
    )
    contact, contact_age, sample_age = _contact_status(trip, device, now, settings)
    through_seq = int(cursor.through_seq) if cursor else 0
    newest_seq = int(trip.last_sample_seq) if trip.last_sample_seq is not None else 0
    return {
        "id": str(trip.id),
        "reference": trip.reference,
        "origin_depot_id": str(trip.origin_depot_id),
        "origin_code": origin.code if origin else "",
        "origin_name": origin.name if origin else "",
        "destination_depot_id": str(trip.destination_depot_id),
        "destination_code": dest.code if dest else "",
        "destination_name": dest.name if dest else "",
        "vehicle_id": str(trip.vehicle_id),
        "vehicle_tag": vehicle.fleet_tag if vehicle else "",
        "device_id": str(trip.device_id) if trip.device_id else None,
        "device_ref": device.device_ref if device else None,
        "state": trip.state,
        "planned_departure_at": normalize_utc_iso(trip.planned_departure_at),
        "started_at": normalize_utc_iso(trip.started_at) if trip.started_at else None,
        "finishing_at": normalize_utc_iso(trip.finishing_at) if trip.finishing_at else None,
        "completed_at": normalize_utc_iso(trip.completed_at) if trip.completed_at else None,
        "final_seq": trip.final_seq,
        "incomplete": trip.incomplete,
        "low_mc": trip.low_mc,
        "high_mc": trip.high_mc,
        "interval_seconds": trip.interval_seconds,
        "policy_version": trip.policy_version,
        "contact_status": contact,
        "contact_age_seconds": contact_age,
        "sample_age_seconds": sample_age,
        "last_observed_at": normalize_utc_iso(trip.last_observed_at) if trip.last_observed_at else None,
        "last_received_at": normalize_utc_iso(trip.last_received_at) if trip.last_received_at else None,
        "last_sample_temp_mc": trip.last_sample_temp_mc,
        "last_sample_seq": trip.last_sample_seq,
        "through_seq": through_seq,
        "evaluation_pending": newest_seq > through_seq,
        "open_incident_count": len(open_incidents),
        "oldest_open_incident_at": (
            normalize_utc_iso(open_incidents[0].detected_at) if open_incidents else None
        ),
        "open_gap_count": len(open_gaps),
        "version": trip.version,
        "completion_reason": trip.completion_reason,
        "cancel_reason": trip.cancel_reason,
    }


def _check_trip_read(db: Session, auth: AuthContext, trip_id: uuid.UUID) -> Trip:
    if not auth.has_any_operational_role():
        raise HTTPException(
            status_code=403,
            detail={"code": "operational_role_required", "message": "An operational depot role is required to view trips"},
        )
    trip = db.execute(select(Trip).where(Trip.id == trip_id)).scalar_one_or_none()
    if trip is None or trip.origin_depot_id not in auth.roles_by_depot:
        raise HTTPException(
            status_code=404,
            detail={"code": "trip_not_found", "message": "Trip not found"},
        )
    return trip


@router.get("/vehicles")
def list_vehicles(
    auth: AuthContext = Depends(require_user),
    db: Session = Depends(get_db),
) -> dict:
    if not auth.has_any_operational_role() and not auth.user.is_fleet_admin:
        raise HTTPException(status_code=403, detail={"code": "forbidden", "message": "Access denied"})
    q = select(Vehicle).order_by(Vehicle.fleet_tag.asc())
    if not auth.user.is_fleet_admin:
        q = q.where(Vehicle.depot_id.in_(list(auth.roles_by_depot.keys())))
    vehicles = db.execute(q).scalars().all()
    devices = db.execute(select(Device)).scalars().all()
    dev_by_vehicle = {d.vehicle_id: d for d in devices if d.disabled_at is None and d.vehicle_id}
    busy_trips = (
        db.execute(select(Trip).where(Trip.state.in_(("active", "finishing")))).scalars().all()
    )
    busy_vehicle_ids = {t.vehicle_id for t in busy_trips}
    return {
        "items": [
            {
                "id": str(v.id),
                "fleet_tag": v.fleet_tag,
                "depot_id": str(v.depot_id),
                "active": v.active,
                "busy": v.id in busy_vehicle_ids,
                "device_id": str(dev_by_vehicle[v.id].id) if v.id in dev_by_vehicle else None,
                "device_ref": dev_by_vehicle[v.id].device_ref if v.id in dev_by_vehicle else None,
            }
            for v in vehicles
        ]
    }


@router.get("/trips")
def list_trips(
    origin: str | None = Query(default=None),
    state: str | None = Query(default=None),
    has_incident: bool | None = Query(default=None),
    contact: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=100),
    cursor: str | None = Query(default=None),
    auth: AuthContext = Depends(require_user),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> dict:
    if not auth.has_any_operational_role():
        raise HTTPException(
            status_code=403,
            detail={"code": "operational_role_required", "message": "An operational depot role is required"},
        )
    allowed_depots = list(auth.roles_by_depot.keys())
    stmt = select(Trip).where(Trip.origin_depot_id.in_(allowed_depots))
    if origin:
        depot = db.execute(select(Depot).where(Depot.code == origin.upper())).scalar_one_or_none()
        if depot is None or depot.id not in auth.roles_by_depot:
            return {"items": [], "next_cursor": None, "server_time": normalize_utc_iso(db_now(db))}
        stmt = stmt.where(Trip.origin_depot_id == depot.id)
    if state:
        stmt = stmt.where(Trip.state == state)
    if has_incident is not None:
        # Issue 25: push open-incident filter into SQL BEFORE loading/serializing trips.
        open_inc_exists = (
            select(Incident.id)
            .where(Incident.trip_id == Trip.id, Incident.closed_at.is_(None))
            .exists()
        )
        stmt = stmt.where(open_inc_exists if has_incident else ~open_inc_exists)

    now = db_now(db)
    trips = list(db.execute(stmt.order_by(Trip.created_at.desc(), Trip.id.asc())).scalars().all())
    if contact:
        # Pre-filter contact status using only device map when requested
        dev_ids = {t.device_id for t in trips if t.device_id is not None}
        devs_pre = (
            {d.id: d for d in db.execute(select(Device).where(Device.id.in_(dev_ids))).scalars().all()}
            if dev_ids
            else {}
        )
        trips = [
            t for t in trips
            if _contact_status(t, devs_pre.get(t.device_id) if t.device_id else None, now, settings)[0] == contact
        ]

    # Sort oldest unanswered alarm first, then active trips, then planned/completed (using SQL-loaded IDs)
    open_inc_map: dict[uuid.UUID, dt.datetime] = {}
    if trips:
        tids = [t.id for t in trips]
        for inc_tid, det_at in db.execute(
            select(Incident.trip_id, Incident.detected_at)
            .where(Incident.trip_id.in_(tids), Incident.closed_at.is_(None))
            .order_by(Incident.detected_at.asc())
        ).all():
            open_inc_map.setdefault(inc_tid, det_at)

    def trip_sort_key(t: Trip) -> tuple[int, str, str]:
        if t.id in open_inc_map:
            return (0, normalize_utc_iso(open_inc_map[t.id]), t.reference)
        if t.state in ("active", "finishing"):
            return (1, normalize_utc_iso(t.started_at) if t.started_at else "", t.reference)
        if t.state == "planned":
            return (2, normalize_utc_iso(t.planned_departure_at), t.reference)
        return (3, normalize_utc_iso(t.completed_at) if t.completed_at else "", t.reference)

    trips.sort(key=trip_sort_key)
    total_count = len(trips)

    offset = 0
    if cursor:
        try:
            offset = max(0, int(cursor))
        except ValueError:
            raise HTTPException(
                status_code=400, detail={"code": "invalid_cursor", "message": "Invalid cursor value"}
            )
    page_trips = trips[offset : offset + limit]
    next_cursor = str(offset + limit) if offset + limit < total_count else None

    # Serialize ONLY the requested page slice (Issue 25).
    p_depots = {t.origin_depot_id for t in page_trips} | {t.destination_depot_id for t in page_trips}
    p_vehicles = {t.vehicle_id for t in page_trips}
    p_devices = {t.device_id for t in page_trips if t.device_id is not None}
    depots = (
        {d.id: d for d in db.execute(select(Depot).where(Depot.id.in_(p_depots))).scalars().all()}
        if p_depots
        else {}
    )
    vehicles = (
        {v.id: v for v in db.execute(select(Vehicle).where(Vehicle.id.in_(p_vehicles))).scalars().all()}
        if p_vehicles
        else {}
    )
    devices = (
        {d.id: d for d in db.execute(select(Device).where(Device.id.in_(p_devices))).scalars().all()}
        if p_devices
        else {}
    )
    page = [
        _serialize_trip(db, t, now, settings, depots=depots, vehicles=vehicles, devices=devices)
        for t in page_trips
    ]
    return {
        "items": page,
        "next_cursor": next_cursor,
        "total_count": total_count,
        "server_time": normalize_utc_iso(now),
    }


@router.post("/trips", status_code=201)
def create_trip(
    body: CreateTripRequest,
    response: Response,
    auth: AuthContext = Depends(require_csrf),
    idem_key: str = Depends(require_idempotency_key),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> Any:
    if body.origin_depot_id not in auth.roles_by_depot:
        raise HTTPException(status_code=404, detail={"code": "depot_not_found", "message": "Origin depot not found"})
    if not auth.has_role_on_depot(body.origin_depot_id, {"dispatcher", "supervisor"}):
        record_audit(
            db,
            actor_class="user",
            actor_ref=actor_alias(str(auth.user.id)),
            action="access_denied",
            entity_type="trip",
            entity_id="create",
            reason_code="role_forbidden",
        )
        db.commit()
        raise HTTPException(status_code=403, detail={"code": "forbidden", "message": "Dispatcher or supervisor role required"})

    digest, replay = check_idempotent_replay(
        db,
        actor_key=f"user:{auth.user.id}",
        operation="create_trip",
        idempotency_key=idem_key,
        payload=body.model_dump(mode="json"),
    )
    if replay is not None:
        return JSONResponse(status_code=replay.http_status, content=replay.response_body)

    dest = db.get(Depot, body.destination_depot_id)
    if dest is None:
        raise HTTPException(status_code=404, detail={"code": "depot_not_found", "message": "Destination depot not found"})
    vehicle = db.get(Vehicle, body.vehicle_id)
    if vehicle is None:
        raise HTTPException(status_code=404, detail={"code": "vehicle_not_found", "message": "Vehicle not found"})

    trip = Trip(
        reference=body.reference.strip(),
        origin_depot_id=body.origin_depot_id,
        destination_depot_id=body.destination_depot_id,
        vehicle_id=body.vehicle_id,
        device_id=None,
        state="planned",
        planned_departure_at=body.planned_departure_at.astimezone(dt.UTC)
        if body.planned_departure_at.tzinfo
        else body.planned_departure_at.replace(tzinfo=dt.UTC),
        low_mc=body.low_mc,
        high_mc=body.high_mc,
        interval_seconds=body.interval_seconds,
        policy_version=1,
        created_by=auth.user.id,
        version=1,
    )
    db.add(trip)
    try:
        db.flush()
    except IntegrityError as exc:
        raise HTTPException(
            status_code=409,
            detail={"code": "duplicate_reference", "message": "A trip with this reference already exists"},
        ) from exc
    db.add(RuleCursor(trip_id=trip.id, through_seq=0))
    record_audit(
        db,
        actor_class="user",
        actor_ref=actor_alias(str(auth.user.id)),
        action="trip_created",
        entity_type="trip",
        entity_id=str(trip.id),
        after_version=1,
    )
    serialized = _serialize_trip(db, trip, db_now(db), settings)
    store_idempotent_receipt(
        db,
        actor_key=f"user:{auth.user.id}",
        operation="create_trip",
        idempotency_key=idem_key,
        request_digest=digest,
        http_status=201,
        response_body=serialized,
    )
    set_etag(response, trip.version)
    return serialized


@router.get("/trips/{trip_id}")
def get_trip(
    trip_id: uuid.UUID,
    response: Response,
    auth: AuthContext = Depends(require_user),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> dict:
    trip = _check_trip_read(db, auth, trip_id)
    now = db_now(db)
    data = _serialize_trip(db, trip, now, settings)
    gaps = (
        db.execute(select(Gap).where(Gap.trip_id == trip.id).order_by(Gap.from_seq.asc()))
        .scalars()
        .all()
    )
    data["gaps"] = [
        {
            "id": str(g.id),
            "from_seq": g.from_seq,
            "to_seq": g.to_seq,
            "detected_at": normalize_utc_iso(g.detected_at),
            "resolved_at": normalize_utc_iso(g.resolved_at) if g.resolved_at else None,
            "resolution": g.resolution,
            "reason": g.reason,
            "late_evidence_after_skip": g.late_evidence_after_skip,
        }
        for g in gaps
    ]
    data["missing_ranges"] = missing_ranges_for_trip(db, trip.id, final_seq=trip.final_seq)
    set_etag(response, trip.version)
    return data


@router.post("/trips/{trip_id}/{action}")
def trip_action(
    trip_id: uuid.UUID,
    action: str,
    body: dict[str, Any],
    response: Response,
    auth: AuthContext = Depends(require_csrf),
    idem_key: str = Depends(require_idempotency_key),
    if_match: str | None = Header(default=None, alias="If-Match"),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> Any:
    if action not in ("dispatch", "cancel", "finish", "complete"):
        raise HTTPException(status_code=404, detail={"code": "unknown_action", "message": "Unknown trip action"})

    trip = _check_trip_read(db, auth, trip_id)
    allowed_roles = {"supervisor"} if action == "complete" else {"dispatcher", "supervisor"}
    if action == "complete":
        allowed_roles = {"dispatcher", "supervisor"}
    if not auth.has_role_on_depot(trip.origin_depot_id, allowed_roles):
        record_audit(
            db,
            actor_class="user",
            actor_ref=actor_alias(str(auth.user.id)),
            action="access_denied",
            entity_type="trip",
            entity_id=str(trip.id),
            reason_code=f"{action}_forbidden",
        )
        db.commit()
        raise HTTPException(status_code=403, detail={"code": "forbidden", "message": "Insufficient role for this action"})

    # Replay idempotent receipt BEFORE checking If-Match version
    digest, replay = check_idempotent_replay(
        db,
        actor_key=f"user:{auth.user.id}",
        operation=f"trip_{action}:{trip_id}",
        idempotency_key=idem_key,
        payload=body,
    )
    if replay is not None:
        resp = JSONResponse(status_code=replay.http_status, content=replay.response_body)
        if "version" in replay.response_body:
            resp.headers["ETag"] = f'"{replay.response_body["version"]}"'
        return resp

    expected_version = parse_if_match(if_match)

    try:
        if action == "dispatch":
            req = DispatchTripRequest.model_validate(body)
            updated = dispatch_trip(
                db,
                trip_id=trip.id,
                expected_version=expected_version,
                actor_user_id=auth.user.id,
                device_id=req.device_id,
            )
        elif action == "cancel":
            req_c = CancelTripRequest.model_validate(body)
            updated = cancel_trip(
                db,
                trip_id=trip.id,
                expected_version=expected_version,
                actor_user_id=auth.user.id,
                reason=req_c.reason,
            )
        elif action == "finish":
            req_f = FinishTripRequest.model_validate(body)
            updated = finish_trip(
                db,
                trip_id=trip.id,
                expected_version=expected_version,
                actor_user_id=auth.user.id,
                final_seq=req_f.final_seq,
            )
        else:
            req_done = CompleteTripRequest.model_validate(body)
            if req_done.as_exception and not auth.has_role_on_depot(
                trip.origin_depot_id, {"supervisor"}
            ):
                raise HTTPException(
                    status_code=403,
                    detail={"code": "supervisor_required", "message": "Only a supervisor may complete a trip as an exception"},
                )
            updated = complete_trip(
                db,
                trip_id=trip.id,
                expected_version=expected_version,
                actor_user_id=auth.user.id,
                as_exception=req_done.as_exception,
                reason=req_done.reason,
            )
    except ServiceError as exc:
        raise raise_service_http(exc) from exc
    except Exception as exc:
        if isinstance(exc, HTTPException):
            raise
        raise HTTPException(status_code=422, detail={"code": "validation_error", "message": "Invalid action payload"}) from exc

    serialized = _serialize_trip(db, updated, db_now(db), settings)
    store_idempotent_receipt(
        db,
        actor_key=f"user:{auth.user.id}",
        operation=f"trip_{action}:{trip_id}",
        idempotency_key=idem_key,
        request_digest=digest,
        http_status=200,
        response_body=serialized,
    )
    set_etag(response, updated.version)
    return serialized


@router.get("/trips/{trip_id}/readings")
def get_trip_readings(
    trip_id: uuid.UUID,
    limit: int = Query(default=200, ge=1, le=500),
    cursor: str | None = Query(default=None),
    order: str = Query(default="asc", pattern="^(asc|desc)$"),
    auth: AuthContext = Depends(require_user),
    db: Session = Depends(get_db),
) -> dict:
    trip = _check_trip_read(db, auth, trip_id)
    stmt = select(Reading).where(Reading.trip_id == trip.id)
    if cursor:
        try:
            obs_str, id_str = cursor.split("|", 1)
            obs_dt = dt.datetime.fromisoformat(obs_str.replace("Z", "+00:00"))
            last_id = uuid.UUID(id_str)
        except Exception as exc:
            raise HTTPException(
                status_code=400, detail={"code": "invalid_cursor", "message": "Invalid readings cursor"}
            ) from exc
        if order == "desc":
            stmt = stmt.where(
                (Reading.observed_at < obs_dt)
                | ((Reading.observed_at == obs_dt) & (Reading.id < last_id))
            )
        else:
            stmt = stmt.where(
                (Reading.observed_at > obs_dt)
                | ((Reading.observed_at == obs_dt) & (Reading.id > last_id))
            )
    if order == "desc":
        order_clauses = (Reading.observed_at.desc(), Reading.id.desc())
    else:
        order_clauses = (Reading.observed_at.asc(), Reading.id.asc())

    rows = db.execute(stmt.order_by(*order_clauses).limit(limit + 1)).scalars().all()
    has_more = len(rows) > limit
    page = rows[:limit]
    next_cursor = (
        f"{normalize_utc_iso(page[-1].observed_at)}|{page[-1].id}" if has_more and page else None
    )
    if order == "desc":
        # Return chronologically ordered points for charting while cursor pages backwards to older rows.
        page = list(reversed(page))
    items = []
    for r in page:
        delay_s = max(0, int((r.received_at - r.observed_at).total_seconds()))
        items.append(
            {
                "id": str(r.id),
                "seq": r.seq,
                "temp_mc": r.temp_mc,
                "observed_at": normalize_utc_iso(r.observed_at),
                "received_at": normalize_utc_iso(r.received_at),
                "processed_at": normalize_utc_iso(r.processed_at) if r.processed_at else None,
                "delay_seconds": delay_s,
                "delayed": delay_s > 30,
                "disposition": r.disposition,
                "trace_id": r.trace_id,
            }
        )
    return {
        "trip_id": str(trip.id),
        "items": items,
        "missing_ranges": missing_ranges_for_trip(db, trip.id, final_seq=trip.final_seq),
        "next_cursor": next_cursor,
        "order": order,
    }


@router.get("/trips/{trip_id}/report.csv")
def export_trip_csv(
    trip_id: uuid.UUID,
    auth: AuthContext = Depends(require_user),
    db: Session = Depends(get_db),
) -> StreamingResponse:
    trip = _check_trip_read(db, auth, trip_id)
    if not auth.has_role_on_depot(trip.origin_depot_id, {"supervisor", "auditor"}):
        raise HTTPException(
            status_code=403,
            detail={"code": "forbidden", "message": "Supervisor or auditor role required for CSV export"},
        )
    readings = (
        db.execute(
            select(Reading).where(Reading.trip_id == trip.id).order_by(Reading.seq.asc())
        )
        .scalars()
        .all()
    )
    gaps = (
        db.execute(select(Gap).where(Gap.trip_id == trip.id).order_by(Gap.from_seq.asc()))
        .scalars()
        .all()
    )
    incidents = (
        db.execute(
            select(Incident).where(Incident.trip_id == trip.id).order_by(Incident.detected_at.asc())
        )
        .scalars()
        .all()
    )
    cursor = db.get(RuleCursor, trip.id)
    record_audit(
        db,
        actor_class="user",
        actor_ref=actor_alias(str(auth.user.id)),
        action="report_exported",
        entity_type="trip",
        entity_id=str(trip.id),
        reason_code="csv_export",
    )
    db.commit()

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        [
            "record_type",
            "trip_reference",
            "trip_state",
            "incomplete",
            "final_seq",
            "through_seq",
            "seq_or_from",
            "to_seq",
            "temp_c",
            "observed_utc",
            "received_utc",
            "delayed",
            "disposition_or_status",
            "detail",
        ]
    )
    through_seq = int(cursor.through_seq) if cursor else 0
    for r in readings:
        delay_s = max(0, int((r.received_at - r.observed_at).total_seconds()))
        writer.writerow(
            [
                "reading",
                safe_csv_cell(trip.reference),
                safe_csv_cell(trip.state),
                str(trip.incomplete).lower(),
                safe_csv_cell(trip.final_seq),
                through_seq,
                r.seq,
                "",
                f"{r.temp_mc / 1000:.3f}",
                normalize_utc_iso(r.observed_at),
                normalize_utc_iso(r.received_at),
                str(delay_s > 30).lower(),
                safe_csv_cell(r.disposition),
                safe_csv_cell(f"delay_s={delay_s}"),
            ]
        )
    for g in gaps:
        writer.writerow(
            [
                "gap",
                safe_csv_cell(trip.reference),
                safe_csv_cell(trip.state),
                str(trip.incomplete).lower(),
                safe_csv_cell(trip.final_seq),
                through_seq,
                g.from_seq,
                g.to_seq,
                "",
                normalize_utc_iso(g.detected_at),
                normalize_utc_iso(g.resolved_at) if g.resolved_at else "",
                "",
                safe_csv_cell(g.resolution or "open"),
                safe_csv_cell(
                    f"late_after_skip={str(g.late_evidence_after_skip).lower()}"
                ),
            ]
        )
    # Issue 05: also emit any missing ranges (including trailing ranges up to final_seq)
    # not already covered by explicit gap review rows.
    recorded_gap_bounds = {(int(g.from_seq), int(g.to_seq)) for g in gaps}
    for mr in missing_ranges_for_trip(db, trip.id, final_seq=trip.final_seq):
        bounds = (mr["from_seq"], mr["to_seq"])
        if bounds not in recorded_gap_bounds:
            writer.writerow(
                [
                    "missing_range",
                    safe_csv_cell(trip.reference),
                    safe_csv_cell(trip.state),
                    str(trip.incomplete).lower(),
                    safe_csv_cell(trip.final_seq),
                    through_seq,
                    mr["from_seq"],
                    mr["to_seq"],
                    "",
                    "",
                    "",
                    "",
                    "missing",
                    "not_received",
                ]
            )
    for inc in incidents:
        writer.writerow(
            [
                "incident",
                safe_csv_cell(trip.reference),
                safe_csv_cell(trip.state),
                str(trip.incomplete).lower(),
                safe_csv_cell(trip.final_seq),
                through_seq,
                safe_csv_cell(inc.first_bad_seq),
                safe_csv_cell(inc.recovered_seq),
                f"{inc.peak_mc / 1000:.3f}" if inc.peak_mc is not None else "",
                normalize_utc_iso(inc.started_at),
                normalize_utc_iso(inc.detected_at),
                "",
                safe_csv_cell("closed" if inc.closed_at else "open"),
                safe_csv_cell(f"kind={inc.kind};dir={inc.direction or 'n/a'};reason={inc.close_reason or ''}"),
            ]
        )

    buf.seek(0)
    filename = f"coldroute-{trip.reference}-report.csv"
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
