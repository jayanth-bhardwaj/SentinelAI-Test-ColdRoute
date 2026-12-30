"""Security utility tests."""

from __future__ import annotations

import datetime as dt

from coldroute.security import (
    actor_alias,
    constant_time_equal,
    hash_opaque_token,
    hash_password,
    reading_payload_digest,
    safe_csv_cell,
    verify_password,
)


def test_argon2id_password_roundtrip():
    h = hash_password("correct-horse-battery-staple")
    assert h.startswith("$argon2id$")
    assert verify_password(h, "correct-horse-battery-staple") is True
    assert verify_password(h, "wrong-password") is False


def test_csv_formula_escaping():
    assert safe_csv_cell("=SUM(A1:A2)") == "'=SUM(A1:A2)"
    assert safe_csv_cell("+1+1") == "'+1+1"
    assert safe_csv_cell("-cmd") == "'-cmd"
    assert safe_csv_cell("@import") == "'@import"
    assert safe_csv_cell("normal text") == "normal text"
    assert safe_csv_cell(None) == ""


def test_reading_digest_canonicalization():
    t1 = dt.datetime(2026, 6, 1, 9, 0, 40, tzinfo=dt.UTC)
    t2 = dt.datetime(2026, 6, 1, 14, 30, 40, tzinfo=dt.timezone(dt.timedelta(hours=5, minutes=30)))
    d1 = reading_payload_digest(
        schema=1, trip_id="ABC", device_id="DEV", seq=45, observed_at=t1, temp_mc=9400
    )
    d2 = reading_payload_digest(
        schema=1, trip_id="abc", device_id="dev", seq=45, observed_at=t2, temp_mc=9400
    )
    assert d1 == d2
    d3 = reading_payload_digest(
        schema=1, trip_id="abc", device_id="dev", seq=45, observed_at=t1, temp_mc=9401
    )
    assert d1 != d3


def test_opaque_token_and_alias():
    tok = "device-secret-token-value-12345"
    assert constant_time_equal(hash_opaque_token(tok), hash_opaque_token(tok))
    alias = actor_alias("user-uuid-1")
    assert alias.startswith("op_")
    assert "user-uuid" not in alias
