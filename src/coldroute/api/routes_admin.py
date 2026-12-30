"""Fleet administration and audit routes."""

from __future__ import annotations

import datetime as dt
import uuid

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from coldroute.api.deps import (
    AuthContext,
    get_db,
    require_fleet_admin,
    require_fleet_admin_read,
    require_idempotency_key,
    require_user,
)
from coldroute.api.schemas import (
    CreateDeviceRequest,
    CreateInvitationRequest,
    CreateMembershipRequest,
    CreateUserRequest,
    DisableDeviceRequest,
)
from coldroute.security import (
    actor_alias,
    generate_opaque_token,
    hash_opaque_token,
    hash_password,
    normalize_utc_iso,
)
from coldroute.storage.db import db_now
from coldroute.storage.models import (
    AuditEvent,
    Depot,
    Device,
    Incident,
    IncidentEvent,
    Invitation,
    Membership,
    NotificationJob,
    Trip,
    User,
    UserSession,
    Vehicle,
)
from coldroute.storage.services import record_audit

router = APIRouter(prefix="/v1", tags=["admin", "audit"])


@router.get("/devices")
def list_devices(
    auth: AuthContext = Depends(require_fleet_admin_read),
    db: Session = Depends(get_db),
) -> dict:
    devices = db.execute(select(Device).order_by(Device.device_ref.asc())).scalars().all()
    vehicles = {v.id: v for v in db.execute(select(Vehicle)).scalars().all()}
    return {
        "items": [
            {
                "id": str(d.id),
                "device_ref": d.device_ref,
                "vehicle_id": str(d.vehicle_id) if d.vehicle_id else None,
                "vehicle_tag": vehicles[d.vehicle_id].fleet_tag if d.vehicle_id in vehicles else None,
                "key_version": d.key_version,
                "disabled_at": normalize_utc_iso(d.disabled_at) if d.disabled_at else None,
                "last_contact_at": normalize_utc_iso(d.last_contact_at) if d.last_contact_at else None,
                "enrolled_at": normalize_utc_iso(d.enrolled_at),
            }
            for d in devices
        ]
    }


@router.post("/devices", status_code=201)
def create_device(
    body: CreateDeviceRequest,
    auth: AuthContext = Depends(require_fleet_admin),
    _idem: str = Depends(require_idempotency_key),
    db: Session = Depends(get_db),
) -> dict:
    raw_secret = generate_opaque_token(32)
    device = Device(
        device_ref=body.device_ref.strip().upper(),
        vehicle_id=body.vehicle_id,
        credential_digest=hash_opaque_token(raw_secret),
        key_version=1,
    )
    db.add(device)
    try:
        db.flush()
    except IntegrityError as exc:
        raise HTTPException(
            status_code=409,
            detail={"code": "device_conflict", "message": "Device reference exists or vehicle already has an active device"},
        ) from exc
    record_audit(
        db,
        actor_class="user",
        actor_ref=actor_alias(str(auth.user.id)),
        action="device_enrolled",
        entity_type="device",
        entity_id=device.device_ref,
        after_version=1,
    )
    # One-time credential display
    return {
        "id": str(device.id),
        "device_ref": device.device_ref,
        "vehicle_id": str(device.vehicle_id) if device.vehicle_id else None,
        "key_version": device.key_version,
        "credential": raw_secret,
    }


@router.post("/devices/{device_id}/rotate")
def rotate_device_key(
    device_id: uuid.UUID,
    auth: AuthContext = Depends(require_fleet_admin),
    _idem: str = Depends(require_idempotency_key),
    db: Session = Depends(get_db),
) -> dict:
    device = db.execute(select(Device).where(Device.id == device_id).with_for_update()).scalar_one_or_none()
    if device is None:
        raise HTTPException(status_code=404, detail={"code": "device_not_found", "message": "Device not found"})
    raw_secret = generate_opaque_token(32)
    before_v = device.key_version
    device.credential_digest = hash_opaque_token(raw_secret)
    device.key_version = before_v + 1
    record_audit(
        db,
        actor_class="user",
        actor_ref=actor_alias(str(auth.user.id)),
        action="device_key_rotated",
        entity_type="device",
        entity_id=device.device_ref,
        before_version=before_v,
        after_version=device.key_version,
    )
    return {
        "id": str(device.id),
        "device_ref": device.device_ref,
        "key_version": device.key_version,
        "credential": raw_secret,
    }


@router.post("/devices/{device_id}/disable")
def disable_device(
    device_id: uuid.UUID,
    body: DisableDeviceRequest,
    auth: AuthContext = Depends(require_fleet_admin),
    _idem: str = Depends(require_idempotency_key),
    db: Session = Depends(get_db),
) -> dict:
    if not body.confirm:
        raise HTTPException(status_code=422, detail={"code": "confirmation_required", "message": "Admin confirmation required"})
    now = db_now(db)
    device = db.execute(select(Device).where(Device.id == device_id).with_for_update()).scalar_one_or_none()
    if device is None:
        raise HTTPException(status_code=404, detail={"code": "device_not_found", "message": "Device not found"})
    device.disabled_at = now
    record_audit(
        db,
        actor_class="user",
        actor_ref=actor_alias(str(auth.user.id)),
        action="device_disabled",
        entity_type="device",
        entity_id=device.device_ref,
        reason_code="admin_disabled",
        detail_note=body.reason.strip(),
        occurred_at=now,
    )
    # If device is on an active trip, ensure a contact incident is opened
    active_trip = db.execute(
        select(Trip).where(Trip.device_id == device.id, Trip.state == "active")
    ).scalar_one_or_none()
    if active_trip is not None:
        existing_contact = db.execute(
            select(Incident).where(
                Incident.trip_id == active_trip.id,
                Incident.kind == "contact",
                Incident.closed_at.is_(None),
            )
        ).scalar_one_or_none()
        if existing_contact is None:
            inc = Incident(
                trip_id=active_trip.id,
                kind="contact",
                started_at=now,
                detected_at=now,
                version=1,
            )
            db.add(inc)
            db.flush()
            db.add(
                IncidentEvent(
                    incident_id=inc.id,
                    version=1,
                    transition="contact_lost_device_disabled",
                    actor_class="user",
                    actor_id=str(auth.user.id),
                    reason=body.reason.strip(),
                    occurred_at=now,
                    recorded_at=now,
                )
            )
    return {
        "id": str(device.id),
        "device_ref": device.device_ref,
        "disabled_at": normalize_utc_iso(now),
    }


@router.get("/users")
def list_users(
    auth: AuthContext = Depends(require_fleet_admin_read),
    db: Session = Depends(get_db),
) -> dict:
    users = db.execute(select(User).order_by(User.login.asc())).scalars().all()
    depots = {d.id: d for d in db.execute(select(Depot)).scalars().all()}
    memberships = db.execute(select(Membership)).scalars().all()
    m_by_user: dict[uuid.UUID, list[dict]] = {}
    for m in memberships:
        d = depots.get(m.depot_id)
        m_by_user.setdefault(m.user_id, []).append(
            {"depot_id": str(m.depot_id), "depot_code": d.code if d else "", "role": m.role}
        )
    return {
        "items": [
            {
                "id": str(u.id),
                "login": u.login,
                "display_name": u.display_name,
                "email": u.email,
                "is_fleet_admin": u.is_fleet_admin,
                "active": u.active,
                "memberships": m_by_user.get(u.id, []),
            }
            for u in users
        ]
    }


@router.post("/users", status_code=201)
def create_user(
    body: CreateUserRequest,
    auth: AuthContext = Depends(require_fleet_admin),
    _idem: str = Depends(require_idempotency_key),
    db: Session = Depends(get_db),
) -> dict:
    user = User(
        login=body.login.strip().lower(),
        display_name=body.display_name.strip(),
        email=body.email.strip().lower(),
        password_hash=hash_password(body.password),
        is_fleet_admin=body.is_fleet_admin,
        active=True,
    )
    db.add(user)
    try:
        db.flush()
    except IntegrityError as exc:
        raise HTTPException(status_code=409, detail={"code": "login_exists", "message": "Login already exists"}) from exc
    record_audit(
        db,
        actor_class="user",
        actor_ref=actor_alias(str(auth.user.id)),
        action="user_created",
        entity_type="user",
        entity_id=actor_alias(str(user.id)),
    )
    return {
        "id": str(user.id),
        "login": user.login,
        "display_name": user.display_name,
        "email": user.email,
        "is_fleet_admin": user.is_fleet_admin,
    }


@router.post("/invitations", status_code=201)
def create_invitation(
    body: CreateInvitationRequest,
    auth: AuthContext = Depends(require_fleet_admin),
    _idem: str = Depends(require_idempotency_key),
    db: Session = Depends(get_db),
) -> dict:
    now = db_now(db)
    raw_token = generate_opaque_token(24)
    inv = Invitation(
        token_hash=hash_opaque_token(raw_token),
        login=body.login.strip().lower(),
        display_name=body.display_name.strip(),
        email=body.email.strip().lower(),
        depot_id=body.depot_id,
        role=body.role,
        is_fleet_admin=body.is_fleet_admin,
        expires_at=now + dt.timedelta(hours=body.ttl_hours),
        created_by=auth.user.id,
    )
    db.add(inv)
    db.flush()
    record_audit(
        db,
        actor_class="user",
        actor_ref=actor_alias(str(auth.user.id)),
        action="invitation_created",
        entity_type="invitation",
        entity_id=str(inv.id),
    )
    return {
        "id": str(inv.id),
        "login": inv.login,
        "expires_at": normalize_utc_iso(inv.expires_at),
        "enrollment_token": raw_token,
    }


@router.post("/memberships", status_code=201)
def add_membership(
    body: CreateMembershipRequest,
    auth: AuthContext = Depends(require_fleet_admin),
    _idem: str = Depends(require_idempotency_key),
    db: Session = Depends(get_db),
) -> dict:
    exists = db.execute(
        select(Membership).where(
            Membership.user_id == body.user_id,
            Membership.depot_id == body.depot_id,
            Membership.role == body.role,
        )
    ).scalar_one_or_none()
    if exists is None:
        db.add(Membership(user_id=body.user_id, depot_id=body.depot_id, role=body.role))
        db.flush()
    record_audit(
        db,
        actor_class="user",
        actor_ref=actor_alias(str(auth.user.id)),
        action="membership_granted",
        entity_type="membership",
        entity_id=f"{actor_alias(str(body.user_id))}:{body.role}",
    )
    return {
        "user_id": str(body.user_id),
        "depot_id": str(body.depot_id),
        "role": body.role,
    }


@router.delete("/memberships", status_code=204)
def remove_membership(
    user_id: uuid.UUID,
    depot_id: uuid.UUID,
    role: str,
    auth: AuthContext = Depends(require_fleet_admin),
    db: Session = Depends(get_db),
) -> None:
    m = db.execute(
        select(Membership).where(
            Membership.user_id == user_id,
            Membership.depot_id == depot_id,
            Membership.role == role,
        )
    ).scalar_one_or_none()
    if m is not None:
        db.delete(m)
        # Revoke active sessions on role removal (section 16)
        now = db_now(db)
        sessions = (
            db.execute(
                select(UserSession).where(
                    UserSession.user_id == user_id, UserSession.revoked_at.is_(None)
                )
            )
            .scalars()
            .all()
        )
        for s in sessions:
            s.revoked_at = now
        record_audit(
            db,
            actor_class="user",
            actor_ref=actor_alias(str(auth.user.id)),
            action="membership_revoked",
            entity_type="membership",
            entity_id=f"{actor_alias(str(user_id))}:{role}",
            occurred_at=now,
        )


@router.get("/audit")
def list_audit_events(
    entity_id: str | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=200),
    auth: AuthContext = Depends(require_user),
    db: Session = Depends(get_db),
) -> dict:
    if not auth.has_any_operational_role() and not auth.user.is_fleet_admin:
        raise HTTPException(status_code=403, detail={"code": "forbidden", "message": "Access denied"})
    stmt = select(AuditEvent)
    if entity_id:
        stmt = stmt.where(AuditEvent.entity_id == entity_id)
    events = db.execute(stmt.order_by(AuditEvent.occurred_at.desc()).limit(limit)).scalars().all()
    # Redact detail notes for auditors
    is_auditor_only = bool(auth.roles_by_depot) and all(
        roles == {"auditor"} for roles in auth.roles_by_depot.values()
    )
    return {
        "items": [
            {
                "id": str(ev.id),
                "occurred_at": normalize_utc_iso(ev.occurred_at),
                "actor_class": ev.actor_class,
                "actor_ref": ev.actor_ref,
                "action": ev.action,
                "entity_type": ev.entity_type,
                "entity_id": ev.entity_id,
                "before_version": ev.before_version,
                "after_version": ev.after_version,
                "reason_code": ev.reason_code,
                "detail_note": None if is_auditor_only else ev.detail_note,
                "trace_id": ev.trace_id,
            }
            for ev in events
        ]
    }


@router.get("/ops/notifications")
def list_notifications_summary(
    auth: AuthContext = Depends(require_user),
    db: Session = Depends(get_db),
) -> dict:
    if not auth.has_any_operational_role():
        raise HTTPException(status_code=403, detail={"code": "forbidden", "message": "Operational role required"})
    now = db_now(db)
    jobs = (
        db.execute(
            select(NotificationJob)
            .join(Incident, Incident.id == NotificationJob.incident_id)
            .join(Trip, Trip.id == Incident.trip_id)
            .where(Trip.origin_depot_id.in_(list(auth.roles_by_depot.keys())))
        )
        .scalars()
        .all()
    )
    counts = {"pending": 0, "sent": 0, "failed": 0, "uncertain": 0, "cancelled": 0}
    oldest_pending_age = 0
    for j in jobs:
        counts[j.status] = counts.get(j.status, 0) + 1
        if j.status == "pending":
            age = max(0, int((now - j.next_due_at.astimezone(dt.UTC)).total_seconds()))
            oldest_pending_age = max(oldest_pending_age, age)
    return {"counts": counts, "oldest_pending_age_seconds": oldest_pending_age}
