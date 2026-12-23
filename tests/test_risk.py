"""Risk-gate and final-decision tests (Phase 9): every veto, the daily-limit
boundary, plan arithmetic, WAIT/NO_TRADE/BUY semantics and the rule that a
high score cannot bypass a hard gate."""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, replace
from zoneinfo import ZoneInfo

import pytest

from config import load_config
from options.contract_selector import ContractSelection
from options.option_evaluator import ContractAssessment
from risk.risk_manager import (
    STATE_BUY_CE,
    STATE_BUY_PE,
    STATE_NO_TRADE,
    STATE_WAIT,
    RiskInputs,
    RiskSettings,
    decide,
    estimate_costs,
    risk_settings_from_config,
)
from signals.signal_manager import InMemorySignalState

ZONE = ZoneInfo("Asia/Kolkata")
NOW = dt.datetime(2026, 12, 14, 10, 30, tzinfo=ZONE)
EXPIRY = dt.date(2026, 12, 17)


@dataclass(frozen=True)
class Candidate:
    candidate_id: str
    direction: str
    setup_type: str = "BREAKOUT_RETEST"
    entry_trigger: float | None = 26000.0
    invalidation_level: float | None = 25980.0
    exit_logic: str = "Exit if a completed 1m candle closes below the level."
    expiry: object = None

    def is_expired_as_of(self, now) -> bool:
        return self.expiry is not None and now > self.expiry


@dataclass(frozen=True)
class Score:
    normalized_score: float = 82.0
    band: str = "STRONG"
    coverage_percent: float = 90.0
    scoring_version: str = "1.0"
    coverage_sufficient: bool = True
    alert_eligible_by_score: bool = True


def assessment(option_type="CE", *, ask=100.0, delta=0.5, passed=True, expiry=EXPIRY,
               key=None, strike=26000.0, extra_metrics=None):
    metrics = {"ask": ask, "ltp": (ask - 0.5) if ask is not None else None}
    if delta is not None:
        metrics["delta"] = delta if option_type == "CE" else -abs(delta)
    if ask is None:
        metrics.pop("ask")
    metrics.update(extra_metrics or {})
    return ContractAssessment(
        instrument_key=key if key is not None else f"{option_type}-{int(strike)}",
        trading_symbol=f"NIFTY {int(strike)} {option_type}",
        option_type=option_type, strike=strike, expiry=expiry, lot_size=65,
        passed=passed,
        fail_reasons=() if passed else ("stale quote: 30.0s old exceeds 10s",),
        quality=0.8 if passed else None, metrics=metrics,
    )


def selection(option_type="CE", chosen=None, considered=()):
    return ContractSelection(
        setup_candidate_id="c-1", setup_direction="BULLISH",
        option_type=option_type, selected=chosen,
        considered=tuple(considered) or ((chosen,) if chosen else ()),
        reasons=("fixture",),
    )


def settings(**overrides) -> RiskSettings:
    params = dict(max_daily_trades=2)
    params.update(overrides)
    return RiskSettings(**params)


def inputs(**overrides) -> RiskInputs:
    params = dict(
        exchange_now=NOW,
        data_gate_allowed=True,
        data_gate_blocking={},
        segment_statuses={"NSE_FO": "NORMAL_OPEN"},
        spot_ltp=26000.0,
        candidates=[Candidate("c-1", "BULLISH")],
        scores={"CE": Score(), "PE": Score()},
        selections={"CE": selection("CE", assessment("CE"))},
        active_expiry=EXPIRY,
    )
    params.update(overrides)
    return RiskInputs(**params)


def run(state=None, cfg=None, **overrides):
    return decide(inputs(**overrides), state or InMemorySignalState(), cfg or settings())


def joined(decision) -> str:
    return " | ".join(decision.veto_reasons + decision.wait_reasons + decision.reasons)


# --------------------------------------------------------------------- BUY
def test_all_checks_passing_yields_buy_ce_with_complete_plan():
    decision = run()
    assert decision.state == STATE_BUY_CE and decision.actionable
    plan = decision.plan
    assert plan is not None
    assert plan.entry_reference_ask == 100.0
    assert (plan.entry_zone_low, plan.entry_zone_high) == (100.0, 100.5)
    assert plan.spot_invalidation == 25980.0
    assert plan.exit_logic.startswith("Exit if")
    assert plan.spot_target == pytest.approx(26040.0)  # 2R beyond 20-point risk
    assert plan.quantity == 65 and plan.lots == 1
    assert plan.delta_used == 0.5
    assert decision.idempotency_key == "2026-12-14:c-1:CE-26000"
    assert decision.contract_symbol == "NIFTY 26000 CE"
    assert decision.score_summary["note"].startswith("evidence ranking")
    assert any("ESTIMATE" in line for line in plan.assumptions)
    assert decision.gates == {
        "data_quality": True, "market_segment_open": True,
        "trading_hours": True, "daily_limit": True,
        "expiry_tradable": True, "ce_pe_same_expiry": True,
    }


def test_plan_arithmetic_matches_hand_calculation():
    plan = run().plan
    # risk: 20-pt spot distance x 0.5 delta = 10 premium points
    assert plan.premium_risk_points_estimate == pytest.approx(10.0)
    assert plan.premium_at_invalidation_estimate == pytest.approx(90.0)
    assert plan.premium_reward_points_estimate == pytest.approx(20.0)
    risk_costs = 2 * 20 + 0.001 * (100 + 90) * 65 + 2 * 0.5 * 65
    reward_costs = 2 * 20 + 0.001 * (100 + 120) * 65 + 2 * 0.5 * 65
    assert plan.cost_estimate_risk_scenario == pytest.approx(risk_costs)
    assert plan.cost_estimate_reward_scenario == pytest.approx(reward_costs)
    assert plan.net_risk_estimate == pytest.approx(650 + risk_costs)
    assert plan.net_reward_estimate == pytest.approx(1300 - reward_costs)
    assert plan.reward_risk_estimate == pytest.approx(
        (1300 - reward_costs) / (650 + risk_costs)
    )
    assert estimate_costs(100.0, 90.0, 65, settings()) == pytest.approx(risk_costs)


def test_bearish_candidate_produces_buy_pe_with_mirrored_levels():
    decision = run(
        spot_ltp=26000.0,
        candidates=[Candidate("c-2", "BEARISH", invalidation_level=26020.0)],
        selections={"PE": selection("PE", assessment("PE", delta=0.5))},
    )
    assert decision.state == STATE_BUY_PE
    assert decision.plan.spot_target == pytest.approx(25960.0)
    assert decision.plan.option_type == "PE"


# ------------------------------------------------------------- hard gates
@pytest.mark.parametrize(
    "overrides, fragment",
    [
        (dict(data_gate_allowed=False,
              data_gate_blocking={"IDX": ("STALE", "old")}), "data-quality gate blocked"),
        (dict(segment_statuses={}), "has not reported a status"),
        (dict(segment_statuses={"NSE_FO": "NORMAL_CLOSE"}), "NORMAL_CLOSE"),
        (dict(exchange_now=dt.datetime(2026, 12, 14, 8, 59, tzinfo=ZONE)), "outside configured trading hours"),
        (dict(exchange_now=dt.datetime(2026, 12, 14, 15, 30, tzinfo=ZONE)), "outside configured trading hours"),
        (dict(exchange_now=dt.datetime(2026, 12, 14, 15, 5, tzinfo=ZONE)), "no new entries after 15:00"),
    ],
)
def test_each_global_gate_forces_no_trade(overrides, fragment):
    decision = run(**overrides)
    assert decision.state == STATE_NO_TRADE and not decision.actionable
    assert decision.plan is None
    assert fragment in joined(decision)


def test_high_score_cannot_bypass_any_hard_gate():
    strong = {"CE": Score(normalized_score=100.0), "PE": Score(normalized_score=100.0)}
    for overrides in (
        dict(data_gate_allowed=False, data_gate_blocking={"X": ("STALE", "r")}),
        dict(segment_statuses={"NSE_FO": "NORMAL_CLOSE"}),
        dict(exchange_now=dt.datetime(2026, 12, 14, 16, 0, tzinfo=ZONE)),
    ):
        decision = run(scores=strong, **overrides)
        assert decision.state == STATE_NO_TRADE and decision.plan is None
    state = InMemorySignalState()
    for index in range(2):
        state._counts[NOW.date()] = 2  # limit already consumed
    assert run(state=state, scores=strong).state == STATE_NO_TRADE


def test_daily_limit_boundary_and_zero_limit():
    state = InMemorySignalState()
    state._counts[NOW.date()] = 1
    assert run(state=state).state == STATE_BUY_CE  # 1 of 2 used -> still allowed
    state._counts[NOW.date()] = 2
    decision = run(state=state)
    assert decision.state == STATE_NO_TRADE
    assert "daily trade limit reached: 2 of 2" in joined(decision)
    assert decision.trades_today == 2 and decision.max_daily_trades == 2
    assert run(cfg=settings(max_daily_trades=0)).state == STATE_NO_TRADE


# ------------------------------------------------------------------- WAIT
def test_no_candidate_waits_after_gates_pass():
    decision = run(candidates=[])
    assert decision.state == STATE_WAIT
    assert "no directional setup candidate" in joined(decision)


def test_score_below_threshold_or_coverage_waits_not_vetoes():
    low = run(scores={"CE": Score(normalized_score=50.0, band="WEAK",
                                  alert_eligible_by_score=False)})
    assert low.state == STATE_WAIT and not low.veto_reasons
    assert "does not reach the alert threshold" in joined(low)
    thin = run(scores={"CE": Score(coverage_percent=20.0, coverage_sufficient=False,
                                   alert_eligible_by_score=False)})
    assert thin.state == STATE_WAIT and "data confidence 20% is below the minimum" in joined(thin)
    missing = run(scores={})
    assert missing.state == STATE_WAIT


def test_conflicting_ce_and_pe_buys_resolve_to_wait():
    decision = run(
        candidates=[Candidate("c-1", "BULLISH"),
                    Candidate("c-2", "BEARISH", invalidation_level=26020.0)],
        selections={"CE": selection("CE", assessment("CE")),
                    "PE": selection("PE", assessment("PE"))},
    )
    assert decision.state == STATE_WAIT and decision.plan is None
    assert "conflicting CE and PE" in joined(decision)


def test_wait_wins_over_no_trade_when_directions_disagree_in_readiness():
    decision = run(
        candidates=[Candidate("c-1", "BULLISH"),
                    Candidate("c-2", "BEARISH", invalidation_level=26020.0)],
        scores={"CE": Score(), "PE": Score(alert_eligible_by_score=False,
                                           normalized_score=40.0, band="POOR")},
        selections={"CE": selection("CE", None)},
    )
    assert decision.state == STATE_WAIT


# --------------------------------------------------------- candidate vetoes
def test_missing_plan_elements_block_signal():
    no_exit = run(candidates=[Candidate("c-1", "BULLISH", exit_logic="  ")])
    assert no_exit.state == STATE_NO_TRADE and "lacks exit logic" in joined(no_exit)
    no_invalidation = run(candidates=[Candidate("c-1", "BULLISH", invalidation_level=None)])
    assert no_invalidation.state == STATE_NO_TRADE
    assert "lacks an invalidation level" in joined(no_invalidation)
    no_trigger = run(candidates=[Candidate("c-1", "BULLISH", entry_trigger=None)])
    assert no_trigger.state == STATE_NO_TRADE and "lacks an entry trigger" in joined(no_trigger)


def test_expired_candidate_is_vetoed():
    expired = Candidate("c-1", "BULLISH", expiry=NOW - dt.timedelta(minutes=1))
    decision = run(candidates=[expired])
    assert decision.state == STATE_NO_TRADE and "has expired" in joined(decision)


def test_failed_or_missing_contract_is_vetoed_with_contract_reasons():
    failed = assessment("CE", passed=False)
    decision = run(selections={"CE": selection("CE", None, considered=[failed])})
    assert decision.state == STATE_NO_TRADE
    assert "no option contract passed evaluation" in joined(decision)
    assert "stale quote" in joined(decision)
    assert run(selections={}).state == STATE_NO_TRADE


def test_invalid_instrument_and_wrong_expiry_are_vetoed():
    no_key = run(selections={"CE": selection("CE", assessment("CE", key=""))})
    assert no_key.state == STATE_NO_TRADE and "no verified instrument key" in joined(no_key)
    wrong = run(selections={"CE": selection("CE", assessment("CE", expiry=dt.date(2026, 12, 24)))})
    assert wrong.state == STATE_NO_TRADE and "is not the active expiry" in joined(wrong)


def test_missing_entry_price_or_spot_is_vetoed():
    no_ask = run(selections={"CE": selection("CE", assessment("CE", ask=None))})
    assert no_ask.state == STATE_NO_TRADE and "no executable ask" in joined(no_ask)
    no_spot = run(spot_ltp=None)
    assert no_spot.state == STATE_NO_TRADE and "spot price unavailable" in joined(no_spot)


def test_spot_beyond_invalidation_and_chasing_are_vetoed():
    beyond = run(spot_ltp=25975.0)
    assert beyond.state == STATE_NO_TRADE and "already beyond the invalidation" in joined(beyond)
    chase = run(spot_ltp=26040.0, candidates=[Candidate("c-1", "BULLISH", entry_trigger=26000.0)])
    assert chase.state == STATE_NO_TRADE and "do not chase" in joined(chase)


def test_undefined_premium_risk_without_reliable_delta_is_vetoed():
    decision = run(selections={"CE": selection("CE", assessment("CE", delta=None))})
    assert decision.state == STATE_NO_TRADE
    assert "premium risk undefined" in joined(decision)
    zero = run(selections={"CE": selection("CE", assessment("CE", delta=0.0))})
    assert zero.state == STATE_NO_TRADE


def test_unacceptable_reward_risk_and_max_loss_are_vetoed():
    low_rr = run(cfg=settings(min_reward_risk=2.0))
    assert low_rr.state == STATE_NO_TRADE and "below the minimum" in joined(low_rr)
    big_loss = run(cfg=settings(max_loss_per_trade=500.0))
    assert big_loss.state == STATE_NO_TRADE and "exceeds the per-trade limit" in joined(big_loss)
    # Costs large enough to erase the reward entirely.
    costly = run(cfg=settings(brokerage_per_order=2000.0))
    assert costly.state == STATE_NO_TRADE and "not positive after costs" in joined(costly)


def test_risk_is_capped_at_premium_paid():
    cheap = assessment("CE", ask=3.0, delta=0.9)
    decision = run(
        selections={"CE": selection("CE", cheap)},
        cfg=settings(min_reward_risk=0.1),
    )
    # 20-pt distance x 0.9 delta = 18 > premium 3 -> risk capped at the whole
    # premium, so no premium stop-loss can be defined and the trade is vetoed.
    assert decision.state == STATE_NO_TRADE
    assert "stop-loss premium is zero" in joined(decision)


def test_plan_carries_premium_target_and_stop_loss_levels():
    plan = run().plan
    assert plan.target_premium == pytest.approx(120.0)   # ask 100 + reward 20
    assert plan.stop_loss_premium == pytest.approx(90.0)  # ask 100 - risk 10
    assert plan.stop_loss_premium < plan.entry_reference_ask < plan.target_premium


# ------------------------------------------------ duplicates / averaging down
def test_duplicate_processing_cannot_create_a_second_signal():
    state = InMemorySignalState()
    first = run(state=state)
    assert first.state == STATE_BUY_CE
    assert state.record_signal(first) is True
    assert state.trades_today(NOW.date()) == 1
    assert state.record_signal(first) is False  # idempotent
    assert state.trades_today(NOW.date()) == 1
    second = run(state=state)
    assert second.state == STATE_NO_TRADE and "duplicate signal" in joined(second)


def test_averaging_down_and_add_on_are_refused():
    state = InMemorySignalState()
    first = run(state=state)
    state.record_signal(first)
    lower = run(
        state=state,
        candidates=[Candidate("c-9", "BULLISH")],
        selections={"CE": selection("CE", assessment("CE", ask=90.0))},
    )
    assert lower.state == STATE_NO_TRADE and "averaging down refused" in joined(lower)
    higher = run(
        state=state,
        candidates=[Candidate("c-9", "BULLISH")],
        selections={"CE": selection("CE", assessment("CE", ask=110.0))},
    )
    assert higher.state == STATE_NO_TRADE and "active signal already exists" in joined(higher)
    state.close_signal(first.plan.instrument_key)
    reopened = run(state=state, candidates=[Candidate("c-9", "BULLISH")])
    assert reopened.state == STATE_BUY_CE


def test_non_actionable_decisions_are_never_recorded():
    state = InMemorySignalState()
    assert state.record_signal(run(candidates=[], state=state)) is False
    assert state.trades_today(NOW.date()) == 0


# ------------------------------------------------- safety / config contracts
def test_decisions_are_explainable_and_deterministic():
    assert run() == run()
    wait = run(candidates=[])
    assert wait.wait_reasons and wait.reasons
    veto = run(segment_statuses={"NSE_FO": "NORMAL_CLOSE"})
    assert veto.veto_reasons


def test_risk_module_exposes_no_order_methods():
    import risk.risk_manager as module

    names = " ".join(dir(module)).lower()
    for fragment in ("place_order", "modify_order", "cancel_order"):
        assert fragment not in names


def test_settings_validation_rejects_bad_values():
    for bad in (
        dict(lots=0), dict(max_daily_trades=-1), dict(target_r_multiple=0.0),
        dict(max_loss_per_trade=0.0), dict(slippage_points=-1.0),
        dict(max_spot_drift_points=0.0),
    ):
        with pytest.raises(ValueError):
            RiskSettings(**bad).validate()


def test_risk_settings_bridge_from_typed_config():
    env = {"UPSTOX_ACCESS_TOKEN": "t", "TELEGRAM_BOT_TOKEN": "t", "TELEGRAM_CHAT_ID": "c"}
    bridged = risk_settings_from_config(load_config(env=env))
    assert bridged.max_daily_trades == 2  # guide default
    assert bridged.last_entry_time == "15:00"
    assert bridged.required_segment == "NSE_FO"
    assert bridged.min_reward_risk == 1.3
