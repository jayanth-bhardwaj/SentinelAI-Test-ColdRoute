"""Authentication routes: login, logout, and /me."""

from __future__ import annotations

import datetime as dt
import uuid

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from coldroute.api.deps import (
    SESSION_COOKIE_NAME,
    AuthContext,
    get_db,
    login_limiter,
    require_csrf,
    require_user,
)
from coldroute.api.schemas import LoginRequest
from coldroute.config import Settings, get_settings
from coldroute.security import (
    actor_alias,
    generate_opaque_token,
    hash_opaque_token,
    verify_password,
)
from coldroute.storage.db import db_now
from coldroute.storage.models import Depot, Membership, User, UserSession
from coldroute.storage.services import record_audit

router = APIRouter(prefix="/v1", tags=["auth"])


def _serialize_me(db: Session, auth: AuthContext, csrf_token: str | None = None) -> dict:
    depots = db.execute(select(Depot)).scalars().all()
    depot_map = {d.id: d for d in depots}
    memberships = []
    for depot_id, roles in auth.roles_by_depot.items():
        d = depot_map.get(depot_id)
        for role in sorted(roles):
            memberships.append(
                {
                    "depot_id": str(depot_id),
                    "depot_code": d.code if d else "",
                    "depot_name": d.name if d else "",
                    "role": role,
                }
            )
    body: dict = {
        "user": {
            "id": str(auth.user.id),
            "login": auth.user.login,
            "display_name": auth.user.display_name,
            "email": auth.user.email,
            "is_fleet_admin": auth.user.is_fleet_admin,
        },
        "memberships": memberships,
        "depots": [
            {"id": str(d.id), "code": d.code, "name": d.name}
            for d in sorted(depots, key=lambda x: x.code)
        ],
    }
    if csrf_token is not None:
        body["csrf_token"] = csrf_token
    return body


@router.post("/auth/login")
def login(
    body: LoginRequest,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> dict:
    client_ip = request.client.host if request.client else "unknown"
    allowed, retry_after = login_limiter.check(
        f"login:{client_ip}:{body.login.lower()}", settings.login_rate_limit_per_min, 60.0
    )
    if not allowed:
        raise HTTPException(
            status_code=429,
            detail={"code": "rate_limited", "message": "Too many login attempts"},
            headers={"Retry-After": str(retry_after)},
        )

    normalized = body.login.strip().lower()
    user = db.execute(select(User).where(User.login == normalized)).scalar_one_or_none()
    if user is None or not user.active or not verify_password(user.password_hash, body.password):
        record_audit(
            db,
            actor_class="anonymous",
            actor_ref=actor_alias(normalized),
            action="login_failed",
            entity_type="session",
            entity_id=normalized,
            reason_code="bad_credentials",
        )
        db.commit()
        raise HTTPException(
            status_code=401,
            detail={"code": "invalid_credentials", "message": "Invalid login or password"},
        )

    now = db_now(db)

    # Rotate any previous session cookie
    prev_token = request.cookies.get(SESSION_COOKIE_NAME)
    if prev_token:
        prev = db.execute(
            select(UserSession).where(UserSession.token_hash == hash_opaque_token(prev_token))
        ).scalar_one_or_none()
        if prev is not None and prev.revoked_at is None:
            prev.revoked_at = now

    raw_session = generate_opaque_token(32)
    raw_csrf = generate_opaque_token(24)
    sess = UserSession(
        id=uuid.uuid4(),
        user_id=user.id,
        token_hash=hash_opaque_token(raw_session),
        csrf_token_hash=hash_opaque_token(raw_csrf),
        created_at=now,
        last_seen_at=now,
        absolute_expires_at=now + dt.timedelta(seconds=settings.session_absolute_seconds),
    )
    db.add(sess)
    db.flush()

    memberships = (
        db.execute(select(Membership).where(Membership.user_id == user.id)).scalars().all()
    )
    roles_by_depot: dict[uuid.UUID, set[str]] = {}
    for m in memberships:
        roles_by_depot.setdefault(m.depot_id, set()).add(m.role)

    record_audit(
        db,
        actor_class="user",
        actor_ref=actor_alias(str(user.id)),
        action="login_succeeded",
        entity_type="session",
        entity_id=str(sess.id),
        occurred_at=now,
    )

    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=raw_session,
        httponly=True,
        secure=settings.cookie_secure,
        samesite="lax",
        path="/",
        max_age=settings.session_absolute_seconds,
    )
    auth = AuthContext(user=user, session_row=sess, roles_by_depot=roles_by_depot)
    return _serialize_me(db, auth, csrf_token=raw_csrf)


@router.get("/me")
def me(
    auth: AuthContext = Depends(require_user),
    db: Session = Depends(get_db),
) -> dict:
    return _serialize_me(db, auth)


@router.post("/auth/logout", status_code=204)
def logout(
    response: Response,
    auth: AuthContext = Depends(require_csrf),
    db: Session = Depends(get_db),
) -> Response:
    now = db_now(db)
    auth.session_row.revoked_at = now
    record_audit(
        db,
        actor_class="user",
        actor_ref=actor_alias(str(auth.user.id)),
        action="logout",
        entity_type="session",
        entity_id=str(auth.session_row.id),
        occurred_at=now,
    )
    response.delete_cookie(key=SESSION_COOKIE_NAME, path="/")
    response.status_code = 204
    return response
