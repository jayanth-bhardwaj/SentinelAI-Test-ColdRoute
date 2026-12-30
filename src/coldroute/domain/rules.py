"""Pure temperature rules engine matching blueprint sections 07 and 08.

No database, web framework, or wall-clock imports allowed in this module.
"""

from __future__ import annotations

import datetime as dt

from coldroute.domain.models import CursorState, Policy, RuleDecision, SampleInput


def classify_temp(temp_mc: int, policy: Policy) -> str:
    """Inclusive range check in integer thousandths of a degree Celsius."""
    if temp_mc > policy.high_mc:
        return "high"
    if temp_mc < policy.low_mc:
        return "low"
    return "in_range"


def reset_streaks_for_skip(state: CursorState, skip_to_seq: int, at_time: dt.datetime) -> tuple[CursorState, RuleDecision]:
    """Reset breach/recovery streaks when a supervisor explicitly skips missing sequences."""
    next_state = CursorState(
        through_seq=skip_to_seq,
        high_streak=0,
        low_streak=0,
        recovery_streak=0,
        first_bad_seq=None,
        first_bad_observed_at=None,
        prev_observed_at=None,
        has_open_temp_incident=state.has_open_temp_incident,
        open_incident_direction=state.open_incident_direction,
        open_incident_recovered=state.open_incident_recovered,
        open_incident_peak_mc=state.open_incident_peak_mc,
        open_incident_min_mc=state.open_incident_min_mc,
    )
    decision = RuleDecision(
        kind="skip_reset",
        seq=skip_to_seq,
        observed_at=at_time,
        note="streaks_reset_after_approved_skip",
    )
    return next_state, decision


def evaluate_sample(
    state: CursorState,
    sample: SampleInput,
    policy: Policy = Policy(),
) -> tuple[CursorState, list[RuleDecision]]:
    """Evaluate a single next contiguous reading strictly in sequence order."""
    if sample.seq != state.through_seq + 1:
        raise ValueError(
            f"Expected contiguous seq {state.through_seq + 1}, got {sample.seq}"
        )

    decisions: list[RuleDecision] = []
    high_streak = state.high_streak
    low_streak = state.low_streak
    recovery_streak = state.recovery_streak
    first_bad_seq = state.first_bad_seq
    first_bad_at = state.first_bad_observed_at
    has_open = state.has_open_temp_incident
    open_dir = state.open_incident_direction
    open_recovered = state.open_incident_recovered
    open_peak = state.open_incident_peak_mc
    open_min = state.open_incident_min_mc

    max_jump = max(20, 2 * policy.interval_seconds)
    if state.prev_observed_at is not None:
        delta = (sample.observed_at - state.prev_observed_at).total_seconds()
        if delta < 0 or delta > max_jump:
            high_streak = 0
            low_streak = 0
            recovery_streak = 0
            first_bad_seq = None
            first_bad_at = None
            note = "backward_time" if delta < 0 else "time_jump"
            decisions.append(
                RuleDecision(
                    kind="discontinuity",
                    seq=sample.seq,
                    observed_at=sample.observed_at,
                    temp_mc=sample.temp_mc,
                    trace_id=sample.trace_id,
                    reading_id=sample.reading_id,
                    note=note,
                )
            )

    classification = classify_temp(sample.temp_mc, policy)

    if classification == "high":
        recovery_streak = 0
        if high_streak == 0:
            first_bad_seq = sample.seq
            first_bad_at = sample.observed_at
        high_streak += 1
        low_streak = 0

        if has_open:
            open_peak = sample.temp_mc if open_peak is None else max(open_peak, sample.temp_mc)
            open_min = sample.temp_mc if open_min is None else min(open_min, sample.temp_mc)
            if open_recovered:
                open_recovered = False
                decisions.append(
                    RuleDecision(
                        kind="temp_recovery_cleared",
                        seq=sample.seq,
                        observed_at=sample.observed_at,
                        temp_mc=sample.temp_mc,
                        direction="high",
                        trace_id=sample.trace_id,
                        reading_id=sample.reading_id,
                        note="abnormal_before_closure",
                    )
                )
            if open_dir != "high":
                open_dir = "high"
                decisions.append(
                    RuleDecision(
                        kind="temp_direction_change",
                        seq=sample.seq,
                        observed_at=sample.observed_at,
                        temp_mc=sample.temp_mc,
                        direction="high",
                        trace_id=sample.trace_id,
                        reading_id=sample.reading_id,
                        note="switched_to_high",
                    )
                )
            else:
                decisions.append(
                    RuleDecision(
                        kind="temp_extend",
                        seq=sample.seq,
                        observed_at=sample.observed_at,
                        temp_mc=sample.temp_mc,
                        direction="high",
                        trace_id=sample.trace_id,
                        reading_id=sample.reading_id,
                    )
                )
        elif high_streak >= policy.breach_streak_required:
            has_open = True
            open_dir = "high"
            open_recovered = False
            open_peak = sample.temp_mc
            open_min = sample.temp_mc
            decisions.append(
                RuleDecision(
                    kind="temp_open",
                    seq=sample.seq,
                    observed_at=sample.observed_at,
                    temp_mc=sample.temp_mc,
                    direction="high",
                    first_bad_seq=first_bad_seq,
                    first_bad_observed_at=first_bad_at,
                    trace_id=sample.trace_id,
                    reading_id=sample.reading_id,
                )
            )

    elif classification == "low":
        recovery_streak = 0
        if low_streak == 0:
            first_bad_seq = sample.seq
            first_bad_at = sample.observed_at
        low_streak += 1
        high_streak = 0

        if has_open:
            open_peak = sample.temp_mc if open_peak is None else max(open_peak, sample.temp_mc)
            open_min = sample.temp_mc if open_min is None else min(open_min, sample.temp_mc)
            if open_recovered:
                open_recovered = False
                decisions.append(
                    RuleDecision(
                        kind="temp_recovery_cleared",
                        seq=sample.seq,
                        observed_at=sample.observed_at,
                        temp_mc=sample.temp_mc,
                        direction="low",
                        trace_id=sample.trace_id,
                        reading_id=sample.reading_id,
                        note="abnormal_before_closure",
                    )
                )
            if open_dir != "low":
                open_dir = "low"
                decisions.append(
                    RuleDecision(
                        kind="temp_direction_change",
                        seq=sample.seq,
                        observed_at=sample.observed_at,
                        temp_mc=sample.temp_mc,
                        direction="low",
                        trace_id=sample.trace_id,
                        reading_id=sample.reading_id,
                        note="switched_to_low",
                    )
                )
            else:
                decisions.append(
                    RuleDecision(
                        kind="temp_extend",
                        seq=sample.seq,
                        observed_at=sample.observed_at,
                        temp_mc=sample.temp_mc,
                        direction="low",
                        trace_id=sample.trace_id,
                        reading_id=sample.reading_id,
                    )
                )
        elif low_streak >= policy.breach_streak_required:
            has_open = True
            open_dir = "low"
            open_recovered = False
            open_peak = sample.temp_mc
            open_min = sample.temp_mc
            decisions.append(
                RuleDecision(
                    kind="temp_open",
                    seq=sample.seq,
                    observed_at=sample.observed_at,
                    temp_mc=sample.temp_mc,
                    direction="low",
                    first_bad_seq=first_bad_seq,
                    first_bad_observed_at=first_bad_at,
                    trace_id=sample.trace_id,
                    reading_id=sample.reading_id,
                )
            )

    else:  # in_range
        high_streak = 0
        low_streak = 0
        first_bad_seq = None
        first_bad_at = None
        if has_open and not open_recovered:
            recovery_streak += 1
            if recovery_streak >= policy.recovery_streak_required:
                open_recovered = True
                decisions.append(
                    RuleDecision(
                        kind="temp_recover",
                        seq=sample.seq,
                        observed_at=sample.observed_at,
                        temp_mc=sample.temp_mc,
                        direction=open_dir,
                        trace_id=sample.trace_id,
                        reading_id=sample.reading_id,
                    )
                )
        else:
            recovery_streak = 0

    next_state = CursorState(
        through_seq=sample.seq,
        high_streak=high_streak,
        low_streak=low_streak,
        recovery_streak=recovery_streak,
        first_bad_seq=first_bad_seq,
        first_bad_observed_at=first_bad_at,
        prev_observed_at=sample.observed_at,
        has_open_temp_incident=has_open,
        open_incident_direction=open_dir,
        open_incident_recovered=open_recovered,
        open_incident_peak_mc=open_peak,
        open_incident_min_mc=open_min,
    )
    return next_state, decisions


def evaluate_prefix(
    initial_state: CursorState,
    samples: list[SampleInput],
    policy: Policy = Policy(),
) -> tuple[CursorState, list[RuleDecision]]:
    """Evaluate a contiguous ordered prefix of readings."""
    state = initial_state
    all_decisions: list[RuleDecision] = []
    for sample in samples:
        state, step_decisions = evaluate_sample(state, sample, policy)
        all_decisions.extend(step_decisions)
    return state, all_decisions
