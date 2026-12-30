"""Device API routes: ingest readings, read active assignment, fetch receipt summary."""

from __future__ import annotations

import json
import uuid

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from coldroute.api.deps import get_db, raise_service_http, require_device
from coldroute.api.schemas import DeviceReadingRequest
from coldroute.storage.db import db_now
from coldroute.storage.models import Device, Reading, Trip
from coldroute.storage.services import (
    ServiceError,
    accept_reading,
    highest_contiguous_received_seq,
    missing_ranges_for_trip,
)

router = APIRouter(prefix="/v1/device", tags=["device"])

MAX_READING_BODY_BYTES = 4096


@router.post("/readings")
async def post_reading(
    request: Request,
    response: Response,
    device: Device = Depends(require_device),
    db: Session = Depends(get_db),
) -> dict:
    raw = await request.body()
    if len(raw) > MAX_READING_BODY_BYTES:
        raise HTTPException(
            status_code=413,
            detail={"code": "payload_too_large", "message": "Reading payload exceeds 4 KiB limit"},
        )
    try:
        parsed_json = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HTTPException(
            status_code=400,
            detail={"code": "malformed_json", "message": "Request body must be valid UTF-8 JSON"},
        ) from exc

    if not isinstance(parsed_json, dict):
        raise HTTPException(
            status_code=400,
            detail={"code": "invalid_payload", "message": "Reading payload must be a JSON object"},
        )

    try:
        payload = DeviceReadingRequest.model_validate(parsed_json)
    except ValidationError as exc:
        raise HTTPException(
            status_code=422,
            detail={"code": "validation_error", "message": "Reading payload failed schema validation", "errors": len(exc.errors())},
        ) from exc

    try:
        result = accept_reading(
            db,
            device=device,
            schema=payload.schema_,
            trip_id=payload.trip_id,
            seq=payload.seq,
            observed_at=payload.observed_at,
            temp_mc=payload.temp_mc,
        )
    except ServiceError as exc:
        if exc.status_code == 409:
            db.commit()  # preserve conflict audit event
        raise raise_service_http(exc) from exc

    db.commit()
    request.state.reading_trace = result.trace_id
    response.status_code = result.http_status
    return {
        "receipt_id": str(result.receipt_id),
        "seq": result.seq,
        "status": result.status,
        "trace_id": result.trace_id,
    }


@router.get("/assignment")
def get_assignment(
    device: Device = Depends(require_device),
    db: Session = Depends(get_db),
) -> dict:
    trip = db.execute(
        select(Trip).where(
            Trip.device_id == device.id,
            Trip.state.in_(("active", "finishing")),
        )
    ).scalar_one_or_none()
    if trip is None:
        return {"device_ref": device.device_ref, "assignment": None}
    return {
        "device_ref": device.device_ref,
        "assignment": {
            "trip_id": str(trip.id),
            "reference": trip.reference,
            "state": trip.state,
            "interval_seconds": trip.interval_seconds,
            "policy_version": trip.policy_version,
            "low_mc": trip.low_mc,
            "high_mc": trip.high_mc,
            "final_seq": trip.final_seq,
            "started_at": trip.started_at.isoformat() if trip.started_at else None,
            "last_received_seq": highest_contiguous_received_seq(db, trip.id),
        },
    }


@router.get("/trips/{trip_id}/receipt")
def get_trip_receipt(
    trip_id: uuid.UUID,
    device: Device = Depends(require_device),
    db: Session = Depends(get_db),
) -> dict:
    trip = db.execute(select(Trip).where(Trip.id == trip_id)).scalar_one_or_none()
    if trip is None or trip.device_id != device.id:
        raise HTTPException(
            status_code=404,
            detail={"code": "trip_not_assigned", "message": "Trip not found for this device"},
        )
    device.last_contact_at = db_now(db)
    highest_seq = (
        db.execute(
            select(Reading.seq)
            .where(Reading.trip_id == trip.id)
            .order_by(Reading.seq.desc())
            .limit(1)
        ).scalar_one_or_none()
        or 0
    )
    return {
        "trip_id": str(trip.id),
        "highest_contiguous_seq": highest_contiguous_received_seq(db, trip.id),
        "highest_received_seq": int(highest_seq),
        "missing_ranges": missing_ranges_for_trip(db, trip.id, final_seq=trip.final_seq),
    }
