"""Immutable dataclasses and enums for pure ColdRoute domain logic."""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from enum import StrEnum


class TripState(StrEnum):
    PLANNED = "planned"
    ACTIVE = "active"
    FINISHING = "finishing"
    COMPLETED = "completed"
    CANCELLED = "cancelled"


class Role(StrEnum):
    DISPATCHER = "dispatcher"
    SUPERVISOR = "supervisor"
    FLEET_ADMIN = "fleet_admin"
    AUDITOR = "auditor"


class IncidentKind(StrEnum):
    TEMPERATURE = "temperature"
    CONTACT = "contact"


@dataclass(frozen=True)
class Policy:
    low_mc: int = 2000
    high_mc: int = 8000
    interval_seconds: int = 10
    breach_streak_required: int = 3
    recovery_streak_required: int = 2


@dataclass(frozen=True)
class SampleInput:
    seq: int
    observed_at: dt.datetime
    temp_mc: int
    trace_id: str = ""
    reading_id: str = ""


@dataclass(frozen=True)
class CursorState:
    through_seq: int = 0
    high_streak: int = 0
    low_streak: int = 0
    recovery_streak: int = 0
    first_bad_seq: int | None = None
    first_bad_observed_at: dt.datetime | None = None
    prev_observed_at: dt.datetime | None = None
    has_open_temp_incident: bool = False
    open_incident_direction: str | None = None  # "high" | "low"
    open_incident_recovered: bool = False
    open_incident_peak_mc: int | None = None
    open_incident_min_mc: int | None = None


@dataclass(frozen=True)
class RuleDecision:
    kind: str
    # kinds:
    #   "discontinuity"
    #   "temp_open"
    #   "temp_extend"
    #   "temp_direction_change"
    #   "temp_recovery_cleared"
    #   "temp_recover"
    #   "skip_reset"
    seq: int
    observed_at: dt.datetime
    temp_mc: int | None = None
    direction: str | None = None  # "high" | "low"
    first_bad_seq: int | None = None
    first_bad_observed_at: dt.datetime | None = None
    trace_id: str = ""
    reading_id: str = ""
    note: str = ""
