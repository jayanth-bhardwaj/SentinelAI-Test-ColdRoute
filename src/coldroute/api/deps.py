"""Authentication, CSRF, rate limiting, idempotency, If-Match, and RBAC dependencies."""

from __future__ import annotations

import collections
import datetime as dt
import threading
import time
import uuid
from dataclasses import dataclass
from typing import Any

from fastapi import Depends, Header, HTTPException, Request, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from coldroute.config import Settings, get_settings
from coldroute.security import (
    actor_alias,
    constant_time_equal,
    hash_opaque_token,
    request_payload_digest,
)
from coldroute.storage.db import db_now, get_session_factory
from coldroute.storage.models import ApiReceipt, Device, Membership, User, UserSession
from coldroute.storage.services import ServiceError, record_audit

SESSION_COOKIE_NAME = "coldroute_session"


class SlidingWindowLimiter:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._buckets: dict[str, collections.deque[float]] = collections.defaultdict(
            collections.deque
        )

    def check(self, key: str, limit: int, window_seconds: float = 60.0) -> tuple[bool, int]:
        now = time.monotonic()
        cutoff = now - window_seconds
        with self._lock:
            dq = self._buckets[key]
            while dq and dq[0] < cutoff:
                dq.popleft()
            if len(dq) >= limit:
                retry_after = max(1, int(window_seconds - (now - dq[0])))
                return False, retry_after
            dq.append(now)
            return True, 0

    def reset(self) -> None:
        with self._lock:
            self._buckets.clear()


login_limiter = SlidingWindowLimiter()
device_limiter = SlidingWindowLimiter()


def get_db() -> Any:
    session = get_session_factory()()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


@dataclass(frozen=True)
class AuthContext:
    user: User
    session_row: UserSession
    roles_by_depot: dict[uuid.UUID, set[str]]

    def all_depot_ids(self) -> set[uuid.UUID]:
        return set(self.roles_by_depot.keys())

    def has_role_on_depot(self, depot_id: uuid.UUID, allowed: set[str]) -> bool:
        return bool(self.roles_by_depot.get(depot_id, set()) & allowed)

    def is_auditor_only_on_depot(self, depot_id: uuid.UUID) -> bool:
        roles = self.roles_by_depot.get(depot_id, set())
        return roles == {"auditor"}

    def has_any_operational_role(self) -> bool:
        return bool(self.roles_by_depot)


def _load_auth_context(session: Session, raw_token: str, settings: Settings) -> AuthContext:
    if not raw_token:
        raise HTTPException(status_code=401, detail={"code": "unauthenticated", "message": "Sign in required"})
    token_hash = hash_opaque_token(raw_token)
    sess = session.execute(
        select(UserSession).where(UserSession.token_hash == token_hash)
    ).scalar_one_or_none()
    if sess is None or sess.revoked_at is not None:
        raise HTTPException(status_code=401, detail={"code": "session_invalid", "message": "Session expired or revoked"})

    now = db_now(session)
    abs_exp = sess.absolute_expires_at.astimezone(dt.UTC)
    last_seen = sess.last_seen_at.astimezone(dt.UTC)
    if now >= abs_exp:
        sess.revoked_at = now
        session.flush()
        raise HTTPException(status_code=401, detail={"code": "session_expired", "message": "Session reached absolute limit"})
    if (now - last_seen).total_seconds() >= settings.session_idle_seconds:
        sess.revoked_at = now
        session.flush()
        raise HTTPException(status_code=401, detail={"code": "session_idle_expired", "message": "Session timed out due to inactivity"})

    user = session.execute(select(User).where(User.id == sess.user_id)).scalar_one_or_none()
    if user is None or not user.active:
        raise HTTPException(status_code=401, detail={"code": "account_disabled", "message": "Account is inactive"})

    sess.last_seen_at = now
    memberships = (
        session.execute(select(Membership).where(Membership.user_id == user.id))
        .scalars()
        .all()
    )
    roles_by_depot: dict[uuid.UUID, set[str]] = collections.defaultdict(set)
    for m in memberships:
        roles_by_depot[m.depot_id].add(m.role)

    session.flush()
    return AuthContext(user=user, session_row=sess, roles_by_depot=dict(roles_by_depot))


def require_user(
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> AuthContext:
    token = request.cookies.get(SESSION_COOKIE_NAME, "")
    return _load_auth_context(db, token, settings)


def require_csrf(
    request: Request,
    auth: AuthContext = Depends(require_user),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
    x_csrf_token: str | None = Header(default=None, alias="X-CSRF-Token"),
) -> AuthContext:
    origin = request.headers.get("origin")
    if origin and origin.rstrip("/") != settings.allowed_origin.rstrip("/"):
        record_audit(
            db,
            actor_class="user",
            actor_ref=actor_alias(str(auth.user.id)),
            action="access_denied",
            entity_type="csrf",
            entity_id=request.url.path,
            reason_code="origin_mismatch",
        )
        db.commit()
        raise HTTPException(
            status_code=403,
            detail={"code": "origin_mismatch", "message": "Cross-origin mutation rejected"},
        )
    if not x_csrf_token or not constant_time_equal(
        hash_opaque_token(x_csrf_token), auth.session_row.csrf_token_hash
    ):
        record_audit(
            db,
            actor_class="user",
            actor_ref=actor_alias(str(auth.user.id)),
            action="access_denied",
            entity_type="csrf",
            entity_id=request.url.path,
            reason_code="csrf_invalid",
        )
        db.commit()
        raise HTTPException(
            status_code=403,
            detail={"code": "csrf_invalid", "message": "Missing or invalid CSRF token"},
        )
    return auth


def require_fleet_admin(auth: AuthContext = Depends(require_csrf)) -> AuthContext:
    if not auth.user.is_fleet_admin:
        raise HTTPException(
            status_code=403,
            detail={"code": "forbidden", "message": "Fleet administrator role required"},
        )
    return auth


def require_fleet_admin_read(auth: AuthContext = Depends(require_user)) -> AuthContext:
    if not auth.user.is_fleet_admin:
        raise HTTPException(
            status_code=403,
            detail={"code": "forbidden", "message": "Fleet administrator role required"},
        )
    return auth


def require_device(
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
    authorization: str | None = Header(default=None),
) -> Device:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(
            status_code=401,
            detail={"code": "device_auth_required", "message": "Bearer device credential required"},
        )
    raw_token = authorization.removeprefix("Bearer ").strip()
    if len(raw_token) < 16:
        raise HTTPException(
            status_code=401,
            detail={"code": "device_auth_invalid", "message": "Invalid device credential"},
        )
    digest = hash_opaque_token(raw_token)
    devices = db.execute(select(Device)).scalars().all()
    matched: Device | None = None
    for d in devices:
        if constant_time_equal(d.credential_digest, digest):
            matched = d
    if matched is None:
        record_audit(
            db,
            actor_class="device",
            actor_ref="unknown",
            action="access_denied",
            entity_type="device_auth",
            entity_id=request.url.path,
            reason_code="invalid_credential",
        )
        db.commit()
        raise HTTPException(
            status_code=401,
            detail={"code": "device_auth_invalid", "message": "Invalid device credential"},
        )
    if matched.disabled_at is not None:
        record_audit(
            db,
            actor_class="device",
            actor_ref=matched.device_ref,
            action="access_denied",
            entity_type="device_auth",
            entity_id=matched.device_ref,
            reason_code="device_disabled",
        )
        db.commit()
        raise HTTPException(
            status_code=403,
            detail={"code": "device_disabled", "message": "Device credential is disabled"},
        )
    allowed, retry_after = device_limiter.check(
        f"dev:{matched.id}", settings.device_rate_limit_per_min, 60.0
    )
    if not allowed:
        raise HTTPException(
            status_code=429,
            detail={"code": "rate_limited", "message": "Too many requests"},
            headers={"Retry-After": str(retry_after)},
        )
    return matched


def parse_if_match(if_match: str | None) -> int:
    if if_match is None or not if_match.strip():
        raise HTTPException(
            status_code=428,
            detail={"code": "if_match_required", "message": "If-Match header with quoted version is required"},
        )
    cleaned = if_match.strip()
    if cleaned.startswith('"') and cleaned.endswith('"'):
        cleaned = cleaned[1:-1]
    if cleaned.startswith("W/"):
        cleaned = cleaned[2:].strip('"')
    try:
        version = int(cleaned)
    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail={"code": "invalid_if_match", "message": "If-Match must contain an integer version"},
        ) from exc
    if version < 1:
        raise HTTPException(
            status_code=400,
            detail={"code": "invalid_if_match", "message": "If-Match version must be >= 1"},
        )
    return version


def require_idempotency_key(
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> str:
    if not idempotency_key or not idempotency_key.strip():
        raise HTTPException(
            status_code=400,
            detail={"code": "idempotency_key_required", "message": "Idempotency-Key header is required"},
        )
    key = idempotency_key.strip()
    if len(key) > 160:
        raise HTTPException(
            status_code=400,
            detail={"code": "idempotency_key_too_long", "message": "Idempotency-Key must be <= 160 chars"},
        )
    return key


def check_idempotent_replay(
    db: Session,
    *,
    actor_key: str,
    operation: str,
    idempotency_key: str,
    payload: Any,
) -> tuple[str, ApiReceipt | None]:
    digest = request_payload_digest(payload)
    existing = db.execute(
        select(ApiReceipt).where(
            ApiReceipt.actor_key == actor_key,
            ApiReceipt.operation == operation,
            ApiReceipt.idempotency_key == idempotency_key,
        )
    ).scalar_one_or_none()
    if existing is not None:
        # Issue 27: honor api_receipts expiry; remove expired row rather than replaying stale receipt.
        now = db_now(db)
        exp = existing.expires_at
        exp_utc = exp.replace(tzinfo=dt.UTC) if exp.tzinfo is None else exp.astimezone(dt.UTC)
        if exp_utc <= now:
            db.delete(existing)
            db.flush()
            return digest, None
        if existing.request_digest != digest:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "idempotency_conflict",
                    "message": "Idempotency-Key was already used with a different request body",
                },
            )
        return digest, existing
    return digest, None


def store_idempotent_receipt(
    db: Session,
    *,
    actor_key: str,
    operation: str,
    idempotency_key: str,
    request_digest: str,
    http_status: int,
    response_body: dict[str, Any],
) -> None:
    now = db_now(db)
    db.add(
        ApiReceipt(
            actor_key=actor_key,
            operation=operation,
            idempotency_key=idempotency_key,
            request_digest=request_digest,
            http_status=http_status,
            response_body=response_body,
            created_at=now,
            expires_at=now + dt.timedelta(hours=48),
        )
    )
    db.flush()


def set_etag(response: Response, version: int) -> None:
    response.headers["ETag"] = f'"{version}"'


def raise_service_http(exc: ServiceError) -> HTTPException:
    detail: dict[str, Any] = {"code": exc.code, "message": exc.message}
    if exc.current_version is not None:
        detail["current_version"] = exc.current_version
    return HTTPException(status_code=exc.status_code, detail=detail)
