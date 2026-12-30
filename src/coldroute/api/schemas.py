"""Strict Pydantic 2 schemas for ColdRoute HTTP interfaces."""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class LoginRequest(StrictModel):
    login: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=256)


class CreateTripRequest(StrictModel):
    reference: str = Field(min_length=2, max_length=64)
    origin_depot_id: uuid.UUID
    destination_depot_id: uuid.UUID
    vehicle_id: uuid.UUID
    planned_departure_at: dt.datetime
    low_mc: int = Field(default=2000, ge=-50000, le=80000)
    high_mc: int = Field(default=8000, ge=-50000, le=80000)
    interval_seconds: int = Field(default=10, ge=1, le=300)

    @field_validator("high_mc")
    @classmethod
    def _range_order(cls, v: int, info: Any) -> int:
        low = info.data.get("low_mc")
        if low is not None and v <= low:
            raise ValueError("high_mc must be strictly greater than low_mc")
        return v


class DispatchTripRequest(StrictModel):
    device_id: uuid.UUID | None = None


class CancelTripRequest(StrictModel):
    reason: str = Field(min_length=3, max_length=500)


class FinishTripRequest(StrictModel):
    final_seq: int = Field(ge=0)


class CompleteTripRequest(StrictModel):
    as_exception: bool = False
    reason: str | None = Field(default=None, max_length=500)


class AckIncidentRequest(StrictModel):
    note: str | None = Field(default=None, max_length=500)


class CloseIncidentRequest(StrictModel):
    reason: str = Field(min_length=10, max_length=500)


class SkipGapRequest(StrictModel):
    reason: str = Field(min_length=10, max_length=500)


class CreateDeviceRequest(StrictModel):
    device_ref: str = Field(min_length=2, max_length=64)
    vehicle_id: uuid.UUID | None = None


class DisableDeviceRequest(StrictModel):
    reason: str = Field(min_length=5, max_length=500)
    confirm: bool = True


class CreateUserRequest(StrictModel):
    login: str = Field(min_length=2, max_length=64)
    display_name: str = Field(min_length=2, max_length=120)
    email: str = Field(min_length=3, max_length=200)
    password: str = Field(min_length=8, max_length=256)
    is_fleet_admin: bool = False


class CreateMembershipRequest(StrictModel):
    user_id: uuid.UUID
    depot_id: uuid.UUID
    role: str = Field(pattern="^(dispatcher|supervisor|auditor)$")


class CreateInvitationRequest(StrictModel):
    login: str = Field(min_length=2, max_length=64)
    display_name: str = Field(min_length=2, max_length=120)
    email: str = Field(min_length=3, max_length=200)
    depot_id: uuid.UUID | None = None
    role: str | None = Field(default=None, pattern="^(dispatcher|supervisor|auditor)$")
    is_fleet_admin: bool = False
    ttl_hours: int = Field(default=24, ge=1, le=168)


class DeviceReadingRequest(StrictModel):
    schema_: int = Field(alias="schema")
    trip_id: uuid.UUID
    seq: int = Field(gt=0)
    observed_at: dt.datetime
    temp_mc: int = Field(ge=-50000, le=80000)

    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class DeviceReadingReceipt(BaseModel):
    receipt_id: str
    seq: int
    status: str
    trace_id: str
