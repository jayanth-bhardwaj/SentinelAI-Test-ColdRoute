"""Pure trip and incident state transition guards."""

from __future__ import annotations

from coldroute.domain.models import TripState


def can_dispatch(state: TripState) -> bool:
    return state == TripState.PLANNED


def can_cancel(state: TripState) -> bool:
    return state == TripState.PLANNED


def can_finish(state: TripState, final_seq: int, max_stored_seq: int) -> tuple[bool, str]:
    if state != TripState.ACTIVE:
        return False, f"trip_not_active:{state}"
    if final_seq < 0:
        return False, "invalid_final_seq"
    if final_seq < max_stored_seq:
        return False, "final_seq_below_stored_sample"
    return True, "ok"


def can_accept_reading(state: TripState, seq: int, final_seq: int | None) -> tuple[bool, str]:
    if state == TripState.ACTIVE:
        return True, "ok"
    if state == TripState.FINISHING:
        if final_seq is not None and seq <= final_seq:
            return True, "ok"
        return False, "seq_after_final_seq"
    return False, f"trip_not_accepting:{state}"


def can_complete(
    *,
    state: TripState,
    through_seq: int,
    final_seq: int | None,
    open_gap_count: int,
    open_incident_count: int,
    as_exception: bool,
    reason: str | None,
) -> tuple[bool, str]:
    if state != TripState.FINISHING:
        return False, f"trip_not_finishing:{state}"
    if final_seq is None:
        return False, "final_seq_missing"
    if as_exception:
        clean_reason = (reason or "").strip()
        if not (10 <= len(clean_reason) <= 500):
            return False, "reason_length_invalid"
        return True, "ok"
    if through_seq < final_seq:
        return False, "cursor_behind_final_seq"
    if open_gap_count > 0:
        return False, "open_gaps_remain"
    if open_incident_count > 0:
        return False, "open_incidents_remain"
    return True, "ok"


def derive_incident_status(
    *,
    acknowledged_at: object | None,
    recovered_at: object | None,
    closed_at: object | None,
    escalated_at: object | None,
) -> str:
    if closed_at is not None:
        return "closed"
    if acknowledged_at is not None and recovered_at is not None:
        return "ready_to_close"
    if acknowledged_at is not None:
        return "acknowledged"
    if recovered_at is not None:
        return "recovered_unacknowledged"
    if escalated_at is not None:
        return "escalated"
    return "open"
