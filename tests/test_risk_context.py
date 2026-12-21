"""Risk decisions with the strategy-context layer: hard rejects, critical missing
inputs, the room-versus-option-target gate, and the data-confidence policy."""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from types import SimpleNamespace

import pytest

from risk.risk_manager import STATE_BUY_CE, STATE_NO_TRADE, STATE_WAIT, RiskSettings
from signals.signal_manager import InMemorySignalState
from test_risk import Candidate, Score, assessment, decide, inputs, selection, settings
from intelligence.market_structure import RoomAssessment


@dataclass(frozen=True)
class FakeAssessment:
    option_type: str = "CE"
    atr: float | None = 10.0
    room: RoomAssessment = field(default_factory=lambda: RoomAssessment(
        True, "next resistance 26100 (prev_high) is 100.0 points away", direction="CE",
        spot=26000.0, stop_distance=20.0, level_price=26100.0, level_score=3.0,
        room_points=100.0, room_ratio=5.0))
    hard_rejects: tuple = ()
    critical_missing: tuple = ()


def run(assessments, cfg=None, **overrides):
    return decide(
        inputs(assessments=assessments, **overrides), InMemorySignalState(),
        settings(**(cfg or {})),
    )


def test_a_clean_assessment_lets_the_signal_through_and_travels_with_the_decision():
    fake = FakeAssessment()
    decision = run({"CE": fake})
    assert decision.state == STATE_BUY_CE
    assert decision.assessment is fake
    assert decision.plan.room_points == 100.0 and decision.plan.room_ratio == 5.0
    assert decision.plan.required_underlying_move == pytest.approx(40.0)  # 2R on a 20 point stop
    assert decision.plan.required_move_basis == "delta"


def test_legacy_callers_without_assessments_are_unchanged():
    decision = decide(inputs(), InMemorySignalState(), settings())
    assert decision.state == STATE_BUY_CE and decision.assessment is None


def test_a_candidate_without_an_assessment_waits_instead_of_passing_unchecked():
    decision = run({})
    assert decision.state == STATE_WAIT and "no strategy assessment" in " ".join(decision.wait_reasons)


def test_hard_rejects_veto_the_setup_with_their_reasons():
    decision = run({"CE": FakeAssessment(hard_rejects=("leg exhausted: 7.2 ATR move",))})
    assert decision.state == STATE_NO_TRADE and not decision.plan
    assert "leg exhausted" in " ".join(decision.veto_reasons)


def test_missing_critical_inputs_wait_even_with_a_perfect_score():
    decision = run({"CE": FakeAssessment(critical_missing=("higher_timeframes", "leg"))},
                   scores={"CE": Score(normalized_score=99.0)})
    assert decision.state == STATE_WAIT and not decision.veto_reasons
    assert "higher_timeframes" in " ".join(decision.wait_reasons)


def test_critical_missing_in_the_score_waits_too():
    @dataclass(frozen=True)
    class MissingScore(Score):
        critical_missing: tuple = ("remaining_room",)
        coverage_sufficient: bool = False
        alert_eligible_by_score: bool = False
    decision = run({"CE": FakeAssessment()}, scores={"CE": MissingScore()})
    assert decision.state == STATE_WAIT and "remaining_room" in " ".join(decision.wait_reasons)


def test_insufficient_room_for_the_option_target_is_rejected():
    # 20 point stop -> 40 point target move; 20 points to resistance (ratio 1.0 clears the
    # pre-plan minimum) leaves 17.5 usable, below 60% of 40 = 24
    tight = RoomAssessment(True, "next resistance 26020 is 20.0 points away", direction="CE",
                           spot=26000.0, stop_distance=20.0, level_price=26020.0, level_score=3.0,
                           room_points=20.0, room_ratio=1.0)
    decision = run({"CE": FakeAssessment(room=tight)})
    assert decision.state == STATE_NO_TRADE
    text = " ".join(decision.veto_reasons)
    assert "insufficient room for the option target" in text and "40.0-point" in text


def test_room_that_covers_the_required_fraction_passes():
    enough = RoomAssessment(True, "x", direction="CE", spot=26000.0, stop_distance=20.0,
                            level_price=26030.0, level_score=3.0, room_points=30.0, room_ratio=1.5)
    # usable = 30 - 0.25*10 = 27.5; needed = 0.6 * 40 = 24 -> passes
    assert run({"CE": FakeAssessment(room=enough)}).state == STATE_BUY_CE


def test_room_fraction_and_buffer_are_configurable():
    enough = RoomAssessment(True, "x", direction="CE", spot=26000.0, stop_distance=20.0,
                            level_price=26030.0, level_score=3.0, room_points=30.0, room_ratio=1.5)
    strict = decide(inputs(assessments={"CE": FakeAssessment(room=enough)}), InMemorySignalState(),
                    settings(room_target_fraction=0.9))
    assert strict.state == STATE_NO_TRADE


def test_open_room_skips_the_target_check():
    open_room = RoomAssessment(True, "no meaningful opposing level", direction="CE", spot=26000.0,
                               stop_distance=20.0, open_room=True)
    assert run({"CE": FakeAssessment(room=open_room)}).state == STATE_BUY_CE


def test_unavailable_room_waits_rather_than_assuming_space():
    unavailable = RoomAssessment(False, "market structure unavailable: ATR unavailable")
    decision = run({"CE": FakeAssessment(room=unavailable)})
    assert decision.state == STATE_WAIT and "remaining-room check unavailable" in " ".join(decision.wait_reasons)


def test_gamma_lowers_the_required_underlying_move_and_is_reported():
    with_gamma = assessment("CE", extra_metrics={"gamma": 0.004})
    decision = decide(
        inputs(assessments={"CE": FakeAssessment()}, selections={"CE": selection("CE", with_gamma)}),
        InMemorySignalState(), settings())
    assert decision.plan.required_move_basis == "delta+gamma"
    assert decision.plan.required_underlying_move < 40.0


def test_a_high_score_never_overrides_a_room_veto():
    tight = RoomAssessment(True, "x", direction="CE", spot=26000.0, stop_distance=20.0,
                           level_price=26010.0, level_score=3.0, room_points=10.0, room_ratio=0.5)
    decision = run({"CE": FakeAssessment(room=tight)}, scores={"CE": Score(normalized_score=100.0)})
    assert decision.state == STATE_NO_TRADE


def test_score_summary_exposes_quality_and_confidence_separately():
    decision = run({"CE": FakeAssessment()})
    summary = decision.score_summary
    assert summary["signal_quality"] == summary["normalized_score"]
    assert summary["data_confidence"] == summary["coverage_percent"]
