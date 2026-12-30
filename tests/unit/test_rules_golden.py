"""Pure rules engine tests including fixtures/trip-104.json golden test and A05 boundaries."""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

from coldroute.domain.models import CursorState, Policy, SampleInput, TripState
from coldroute.domain.rules import evaluate_prefix, evaluate_sample, reset_streaks_for_skip
from coldroute.domain.transitions import can_complete, can_finish

FIXTURES_DIR = Path(__file__).resolve().parents[2] / "fixtures"


def _parse_iso(value: str) -> dt.datetime:
    return dt.datetime.fromisoformat(value.replace("Z", "+00:00"))


def test_trip_104_golden_fixture():
    fixture = json.loads((FIXTURES_DIR / "trip-104.json").read_text(encoding="utf-8"))
    policy = Policy(
        low_mc=fixture["low_mc"],
        high_mc=fixture["high_mc"],
        interval_seconds=fixture["interval_seconds"],
    )
    samples = [
        SampleInput(
            seq=s["seq"],
            observed_at=_parse_iso(s["observed_at"]),
            temp_mc=s["temp_mc"],
            trace_id=f"{s['seq']:032x}",
            reading_id=f"r-{s['seq']}",
        )
        for s in fixture["samples"]
    ]
    init = CursorState(through_seq=fixture["cursor_before"])
    final_state, decisions = evaluate_prefix(init, samples, policy)

    expected = fixture["expected"]
    assert final_state.through_seq == expected["through_seq"]
    opens = [d for d in decisions if d.kind == "temp_open"]
    recovers = [d for d in decisions if d.kind == "temp_recover"]
    assert len(opens) == expected["temperature_incidents"]
    assert opens[0].first_bad_seq == expected["first_bad_seq"]
    assert opens[0].seq == expected["detected_seq"]
    assert opens[0].direction == "high"
    assert len(recovers) == 1
    assert recovers[0].seq == expected["recovered_seq"]
    assert final_state.open_incident_peak_mc == expected["peak_mc"]
    assert final_state.open_incident_recovered is True


def test_a05_boundary_and_side_switching():
    base = dt.datetime(2026, 6, 1, 9, 0, 0, tzinfo=dt.UTC)
    temps = [2000, 8000, 1999, 8001, 1999, 1999, 1999]
    samples = [
        SampleInput(seq=i, observed_at=base + dt.timedelta(seconds=(i - 1) * 10), temp_mc=t)
        for i, t in enumerate(temps, start=1)
    ]
    # First 5 must produce zero opens
    st5, dec5 = evaluate_prefix(CursorState(), samples[:5])
    assert [d for d in dec5 if d.kind == "temp_open"] == []
    assert st5.low_streak == 1
    assert st5.first_bad_seq == 5

    # Including 6 and 7 opens ONE low incident starting at 5
    st7, dec7 = evaluate_prefix(st5, samples[5:])
    opens = [d for d in dec7 if d.kind == "temp_open"]
    assert len(opens) == 1
    assert opens[0].direction == "low"
    assert opens[0].first_bad_seq == 5
    assert opens[0].seq == 7
    assert st7.through_seq == 7


def test_time_jump_and_backward_time_reset_streaks():
    base = dt.datetime(2026, 6, 1, 9, 0, 0, tzinfo=dt.UTC)
    s1 = SampleInput(seq=1, observed_at=base, temp_mc=9000)
    s2 = SampleInput(seq=2, observed_at=base + dt.timedelta(seconds=10), temp_mc=9100)
    st, _ = evaluate_prefix(CursorState(), [s1, s2])
    assert st.high_streak == 2

    # Jump by 25 seconds (> 20s) resets streak before evaluating s3
    s3 = SampleInput(seq=3, observed_at=base + dt.timedelta(seconds=35), temp_mc=9200)
    st, dec = evaluate_sample(st, s3)
    assert any(d.kind == "discontinuity" and d.note == "time_jump" for d in dec)
    assert not any(d.kind == "temp_open" for d in dec)
    assert st.high_streak == 1
    assert st.first_bad_seq == 3

    # Backward time resets again
    s4 = SampleInput(seq=4, observed_at=base + dt.timedelta(seconds=30), temp_mc=9300)
    st, dec = evaluate_sample(st, s4)
    assert any(d.kind == "discontinuity" and d.note == "backward_time" for d in dec)
    assert st.high_streak == 1


def test_abnormal_before_closure_clears_recovery():
    base = dt.datetime(2026, 6, 1, 9, 0, 0, tzinfo=dt.UTC)
    temps = [9000, 9100, 9200, 5000, 5100, 9300]
    samples = [
        SampleInput(seq=i, observed_at=base + dt.timedelta(seconds=i * 10), temp_mc=t)
        for i, t in enumerate(temps, start=1)
    ]
    st, dec = evaluate_prefix(CursorState(), samples)
    kinds = [d.kind for d in dec]
    assert "temp_open" in kinds
    assert "temp_recover" in kinds
    assert "temp_recovery_cleared" in kinds
    assert st.open_incident_recovered is False


def test_skip_resets_streaks():
    st = CursorState(through_seq=11, high_streak=2, first_bad_seq=10)
    next_st, dec = reset_streaks_for_skip(st, 12, dt.datetime(2026, 6, 1, 9, 5, 0, tzinfo=dt.UTC))
    assert next_st.through_seq == 12
    assert next_st.high_streak == 0
    assert next_st.first_bad_seq is None
    assert dec.kind == "skip_reset"


def test_trip_transition_guards():
    assert can_finish(TripState.ACTIVE, 10, 10) == (True, "ok")
    assert can_finish(TripState.ACTIVE, 9, 10)[0] is False
    assert (
        can_complete(
            state=TripState.FINISHING,
            through_seq=9,
            final_seq=10,
            open_gap_count=0,
            open_incident_count=0,
            as_exception=False,
            reason=None,
        )[0]
        is False
    )
    assert can_complete(
        state=TripState.FINISHING,
        through_seq=9,
        final_seq=10,
        open_gap_count=1,
        open_incident_count=1,
        as_exception=True,
        reason="Supervisor approved incomplete closure",
    ) == (True, "ok")
