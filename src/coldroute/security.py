"""Security utilities: Argon2id, constant-time device auth, digests, CSRF, CSV escaping."""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import json
import os
import secrets
from typing import Any

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

_ph = PasswordHasher(time_cost=2, memory_cost=65536, parallelism=2)


def hash_password(password: str) -> str:
    return _ph.hash(password)


def verify_password(password_hash: str, password: str) -> bool:
    try:
        return _ph.verify(password_hash, password)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


def generate_opaque_token(num_bytes: int = 32) -> str:
    return secrets.token_urlsafe(num_bytes)


def hash_opaque_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def constant_time_equal(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


def generate_trace_id() -> str:
    return os.urandom(16).hex()


def normalize_utc_iso(value: dt.datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=dt.UTC)
    else:
        value = value.astimezone(dt.UTC)
    # Strip trailing zeros only if subsecond present; keep exact ISO seconds for canonical hash
    if value.microsecond == 0:
        return value.strftime("%Y-%m-%dT%H:%M:%SZ")
    return value.isoformat().replace("+00:00", "Z")


def reading_payload_digest(
    *,
    schema: int,
    trip_id: str,
    device_id: str,
    seq: int,
    observed_at: dt.datetime,
    temp_mc: int,
) -> str:
    canonical = json.dumps(
        {
            "schema": schema,
            "trip_id": str(trip_id).lower(),
            "device_id": str(device_id).lower(),
            "seq": int(seq),
            "observed_at": normalize_utc_iso(observed_at),
            "temp_mc": int(temp_mc),
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def request_payload_digest(payload: Any) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def safe_csv_cell(value: Any) -> str:
    """Escape spreadsheet formulas (=, +, -, @, tab, CR) in exported text fields."""
    if value is None:
        return ""
    text = str(value)
    if text and text[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + text
    return text


def actor_alias(actor_id: str) -> str:
    """Opaque short alias for monitoring/security logs without personal identifiers."""
    digest = hashlib.sha256(f"coldroute-alias:{actor_id}".encode()).hexdigest()
    return f"op_{digest[:6]}"
