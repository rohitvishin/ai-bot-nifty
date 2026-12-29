"""M1-CONF decision layer: hard gates, contract validation and the premium-based 2R plan.
Ported from the VX decision tests: every gate, threshold and premium rule must be preserved."""
from __future__ import annotations

import dataclasses
import datetime as dt
from types import SimpleNamespace

import pytest

from options.contract_selector import ContractSelection, select_contract
from options.option_evaluator import ContractAssessment, ContractQuoteView, OptionSettings
from risk.risk_manager import RiskSettings
from m1_fixtures import ZONE, fake_m1_signal as fake_signal
from risk.m1_decision import M1RiskInputs, decide_m1
from signals.m1_runner import candidate_for
from signals.signal_manager import InMemorySignalState

NOW = dt.datetime(2026, 12, 14, 10, 30, 5, tzinfo=ZONE)
EXPIRY = dt.date(2026, 12, 17)
SPOT = 26000.0


def assessment(**metrics):
    base = {"ask": 100.0, "bid": 99.0, "ltp": 99.5, "delta": 0.5, "gamma": 0.001}
    base.update(metrics)
    return ContractAssessment(
        instrument_key="NSE_FO|52814", trading_symbol="NIFTY 26000 CE 17 DEC 26", option_type="CE",
        strike=26000.0, expiry=EXPIRY, lot_size=65, passed=True,
        cautions=("expires in 3 days",), quality=0.8, metrics=base,
    )


def selection(selected=None, considered=()):
    return ContractSelection("c", "BULLISH", "CE", selected, tuple(considered), ("ok",))


def inputs(**kw):
    signal = kw.pop("signal", None) or fake_signal(NOW - dt.timedelta(seconds=10), stop_level=25975.0, close=SPOT)
    values = dict(
        exchange_now=NOW, data_gate_allowed=True, data_gate_blocking={},
        segment_statuses={"NSE_FO": "NORMAL_OPEN"}, spot_ltp=SPOT, signal=signal,
        selection=selection(assessment()), active_expiry=EXPIRY, signal_validity_seconds=120.0,
    )
    values.update(kw)
    return M1RiskInputs(**values)


def decide(state=None, settings=None, **kw):
    return decide_m1(inputs(**kw), state or InMemorySignalState(), settings or RiskSettings(max_daily_trades=2))


class Boom:
    """SignalState stub with scripted answers."""
    def __init__(self, trades=0, duplicate=False, active=None):
        self.trades, self.duplicate, self.active = trades, duplicate, active
    def trades_today(self, _d): return self.trades
    def is_duplicate(self, _k): return self.duplicate
    def active_entry_reference(self, _k): return self.active


# ------------------------------------------------------------------ the plan
def test_actionable_decision_has_a_premium_stop_and_a_two_r_premium_target():
    result = decide()
    assert result.actionable and result.decision.state == "BUY_CE" and result.decision.option_type == "CE"
    plan = result.decision.plan
    distance = SPOT - 25975.0                                  # underlying stop distance, inside 1-4 ATR (10..40)
    assert plan.premium_risk_points_estimate == pytest.approx(0.5 * distance)          # delta x distance
    assert plan.stop_loss_premium == pytest.approx(100.0 - 12.5)
    assert plan.target_premium == pytest.approx(100.0 + 2 * 12.5)                      # 2R of the PREMIUM risk
    assert (plan.target_premium - plan.entry_reference_ask) == pytest.approx(2 * (plan.entry_reference_ask - plan.stop_loss_premium))
    assert plan.spot_invalidation == pytest.approx(25975.0) and plan.entry_reference_ask == 100.0
    assert plan.required_underlying_move is None and plan.room_ratio is None   # no old room logic
    d = result.decision
    assert d.setup_type == "M1_CONF" and d.setup_candidate_id == fake_signal(NOW - dt.timedelta(seconds=10)).signal_id
    assert d.idempotency_key.endswith(":NSE_FO|52814") and d.score_summary["strategy"] == "M1-CONF"
    assert d.score_summary["band"] == "NOT_APPLICABLE"            # explicit: M1-CONF has no score
    assert all(d.gates.values()), d.gates


def test_target_is_never_the_index_move_multiplied_into_premium():
    narrow = decide(signal=fake_signal(NOW - dt.timedelta(seconds=10), stop_level=25985.0, close=SPOT))   # 15 pt stop
    wide = decide(signal=fake_signal(NOW - dt.timedelta(seconds=10), stop_level=25965.0, close=SPOT))     # 35 pt stop
    for result, points in ((narrow, 15.0), (wide, 35.0)):
        plan = result.decision.plan
        assert plan.premium_reward_points_estimate == pytest.approx(2 * plan.premium_risk_points_estimate)
        assert plan.spot_target == pytest.approx(SPOT + 2 * points)             # informational underlying level only
        assert plan.target_premium != pytest.approx(plan.entry_reference_ask + 2 * points)


def test_bearish_signal_buys_a_put_with_the_same_premium_arithmetic():
    signal = fake_signal(NOW - dt.timedelta(seconds=10), direction="BEARISH", stop_level=26025.0, close=SPOT)
    pe = dataclasses.replace(assessment(), option_type="PE", trading_symbol="NIFTY 26000 PE 17 DEC 26")
    result = decide(signal=signal, selection=ContractSelection("c", "BEARISH", "PE", pe, (pe,), ()))
    assert result.decision.state == "BUY_PE" and result.decision.plan.option_type == "PE"
    assert result.decision.setup_type == "M1_CONF" and result.decision.plan.spot_invalidation == pytest.approx(26025.0)
    assert result.decision.plan.stop_loss_premium == pytest.approx(87.5)


def test_m1_stop_is_used_as_given_and_never_re_clamped_against_the_spot():
    """P6: the 1-4 ATR clamp was applied by the strategy against the confirmation close."""
    for stop in (25995.0, 25975.0, 25940.0):            # 0.5, 2.5 and 6 ATR from the live spot
        result = decide(signal=fake_signal(NOW - dt.timedelta(seconds=10), stop_level=stop, close=SPOT),
                        settings=RiskSettings(max_daily_trades=2, min_reward_risk=1.0, max_loss_per_trade=1e9))
        assert result.stop_level == stop
        assert not any("ATR" in r for r in result.validation_reasons), result.validation_reasons
        if result.actionable:
            assert result.decision.plan.spot_invalidation == pytest.approx(stop)
    # The cost-adjusted reward/risk control still applies to a tight stop (not bypassed).
    tight = decide(signal=fake_signal(NOW - dt.timedelta(seconds=10), stop_level=25995.0, close=SPOT))
    assert not tight.actionable and any("below the minimum" in r for r in tight.risk_reasons)


@pytest.mark.parametrize("direction,stop", [("BULLISH", 26010.0), ("BULLISH", SPOT),
                                            ("BEARISH", 25990.0), ("BEARISH", SPOT)])
def test_spot_already_at_or_through_the_stop_is_rejected(direction, stop):
    result = decide(signal=fake_signal(NOW - dt.timedelta(seconds=10), direction=direction,
                                       stop_level=stop, close=SPOT))
    assert not result.actionable and result.decision.plan is None
    assert any("already at or through the M1-CONF stop" in r for r in result.validation_reasons)
    assert result.decision.gates["stop_on_correct_side"] is False


# --------------------------------------------------- premium plan cannot be built -> blocked with a reason
@pytest.mark.parametrize("metrics,text", [
    ({"delta": None}, "no reliable delta"),
    ({"delta": 0.0}, "no reliable delta"),
    ({"ask": None}, "no executable ask"),
    ({"ask": 0.0}, "no executable ask"),
])
def test_missing_ask_or_delta_blocks_the_alert_and_says_why(metrics, text):
    result = decide(selection=selection(assessment(**metrics)))
    assert not result.actionable and result.decision.plan is None
    assert any(text in r for r in result.validation_reasons), result.validation_reasons


def test_a_stop_premium_of_zero_blocks_instead_of_inventing_a_stop():
    result = decide(selection=selection(assessment(ask=10.0, bid=9.5)))       # delta x distance (12.5) exceeds the premium
    assert not result.actionable and any("stop-loss premium is zero" in r for r in result.validation_reasons)


# ------------------------------------------------------------------ contract and quote validation
def failing(reason):
    return ContractAssessment(
        instrument_key="NSE_FO|1", trading_symbol="NIFTY 26000 CE", option_type="CE", strike=26000.0,
        expiry=EXPIRY, lot_size=65, passed=False, fail_reasons=(reason,),
    )


def test_no_contract_passed_lists_the_failure_reasons():
    result = decide(selection=selection(None, [failing("stale quote: 41.0s old exceeds 10s")]))
    assert not result.actionable
    assert "no option contract passed evaluation" in result.validation_reasons[0]
    assert any("stale quote" in r for r in result.validation_reasons)


def test_selection_missing_entirely_blocks():
    result = decide(selection=None)
    assert not result.actionable and "no option contract passed evaluation" in result.validation_reasons[0]


def _contract(expiry, key="NSE_FO|9"):
    return SimpleNamespace(instrument_key=key, trading_symbol="NIFTY 26000 CE", option_type="CE",
                           strike=26000.0, expiry=expiry, lot_size=65)


def _view(**kw):
    base = dict(instrument_key="NSE_FO|9", ltp=100.0, bid_price=99.5, ask_price=100.5, bid_qty=500, ask_qty=500,
                volume_today=50000, oi=90000.0, greeks={"delta": 0.5, "gamma": 0.001, "theta": -8.0, "vega": 4.0},
                iv=0.14, age_seconds=1.0)
    base.update(kw)
    return ContractQuoteView(**base)


def real_selection(contract, view, now=NOW):
    candidate = candidate_for(fake_signal(now - dt.timedelta(seconds=10)), 120.0)
    return select_contract(candidate, [contract], 26000.0, 50.0, contract.expiry, {"NSE_FO|9": view} if view else {}, now,
                           OptionSettings(strike_offsets=(0,)))


def test_expired_contract_is_rejected_by_the_real_selector_and_never_reaches_a_plan():
    sel = real_selection(_contract(dt.date(2026, 12, 10)), _view())
    result = decide(selection=sel, active_expiry=dt.date(2026, 12, 10))
    assert sel.selected is None and not result.actionable
    assert any("no longer tradable" in r for r in result.risk_reasons)
    assert any("not tradable" in r for r in sel.reasons)           # the selector refused to consider any contract


def test_stale_quote_is_rejected_by_the_real_selector():
    sel = real_selection(_contract(EXPIRY), _view(age_seconds=60.0))
    result = decide(selection=sel)
    assert sel.selected is None and not result.actionable
    assert any("stale quote" in r for r in result.validation_reasons)


def test_missing_quote_is_rejected_by_the_real_selector():
    sel = real_selection(_contract(EXPIRY), None)
    result = decide(selection=sel)
    assert sel.selected is None and not result.actionable
    assert any("no usable option LTP" in r or "critical data missing" in r for r in result.validation_reasons)


def test_a_good_quote_passes_the_real_selector_and_produces_a_plan():
    sel = real_selection(_contract(EXPIRY), _view())
    assert sel.selected is not None
    result = decide(selection=sel)
    assert result.actionable, (result.validation_reasons, result.risk_reasons)


def test_selected_contract_must_use_the_active_expiry():
    other = dataclasses.replace(assessment(), expiry=dt.date(2026, 12, 24))
    result = decide(selection=selection(other))
    assert not result.actionable and any("not the active expiry" in r for r in result.validation_reasons)


# ------------------------------------------------------------------ signal freshness and spot
def test_signal_older_than_its_validity_is_blocked():
    old = fake_signal(NOW - dt.timedelta(seconds=300), stop_level=25975.0, close=SPOT)
    result = decide(signal=old)
    assert not result.actionable and any("signal expired" in r for r in result.validation_reasons)


def test_missing_spot_blocks_sizing():
    result = decide(spot_ltp=None)
    assert not result.actionable and any("spot price unavailable" in r for r in result.validation_reasons)


def test_spot_that_ran_away_from_the_signal_candle_is_not_chased():
    result = decide(spot_ltp=SPOT + 40.0, signal=fake_signal(NOW - dt.timedelta(seconds=10), stop_level=26005.0, close=SPOT))
    assert not result.actionable and any("do not chase" in r for r in result.risk_reasons)


# ------------------------------------------------------------------ existing risk controls are preserved
def test_data_quality_gate_blocks():
    result = decide(data_gate_allowed=False, data_gate_blocking={"NSE_INDEX|Nifty 50": ["stale feed"]})
    assert not result.actionable and "data-quality gate" in result.risk_reasons[0] and not result.decision.gates["data_quality"]


@pytest.mark.parametrize("status", [None, "CLOSED", "PRE_OPEN"])
def test_closed_or_unknown_segment_blocks(status):
    result = decide(segment_statuses={} if status is None else {"NSE_FO": status})
    assert not result.actionable and not result.decision.gates["market_segment_open"]


def test_no_entries_outside_hours_or_after_the_last_entry_time():
    late = decide(exchange_now=NOW.replace(hour=15, minute=5), signal=fake_signal(NOW.replace(hour=15, minute=5) - dt.timedelta(seconds=5), stop_level=25975.0, close=SPOT))
    assert not late.actionable and any("last entry time" in r for r in late.risk_reasons)
    early = decide(exchange_now=NOW.replace(hour=8, minute=0))
    assert not early.actionable and any("outside configured trading hours" in r for r in early.risk_reasons)


def test_daily_trade_limit_is_enforced():
    result = decide(state=Boom(trades=2))
    assert not result.actionable and any("daily trade limit reached" in r for r in result.risk_reasons)


def test_expired_active_expiry_blocks_every_signal():
    result = decide(active_expiry=dt.date(2026, 12, 11))
    assert not result.actionable and not result.decision.gates["expiry_tradable"]


def test_duplicate_signal_is_blocked():
    result = decide(state=Boom(duplicate=True))
    assert not result.actionable and any("duplicate signal" in r for r in result.risk_reasons)


def test_averaging_down_and_active_contract_are_blocked():
    below = decide(state=Boom(active=101.0))
    assert not below.actionable and any("averaging down refused" in r for r in below.risk_reasons)
    same = decide(state=Boom(active=90.0))
    assert not same.actionable and any("already exists on this contract" in r for r in same.risk_reasons)


def test_reward_risk_after_costs_and_max_loss_are_enforced():
    strict = decide(settings=RiskSettings(max_daily_trades=2, min_reward_risk=3.0))
    assert not strict.actionable and any("below the minimum" in r for r in strict.risk_reasons)
    tiny = decide(settings=RiskSettings(max_daily_trades=2, max_loss_per_trade=100.0))
    assert not tiny.actionable and any("per-trade limit" in r for r in tiny.risk_reasons)


def test_every_blocked_decision_carries_no_plan_no_key_and_a_reason():
    for result in (decide(selection=None), decide(state=Boom(trades=9)), decide(spot_ltp=None), decide(state=Boom(duplicate=True))):
        d = result.decision
        assert d.state == "NO_TRADE" and d.plan is None and d.idempotency_key is None
        assert d.veto_reasons and set(d.veto_reasons) == set(result.validation_reasons + result.risk_reasons)


def test_decide_is_pure_and_has_no_order_capability():
    import ast
    import risk.m1_decision as module
    tree = ast.parse(open(module.__file__).read())
    imported = {a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    imported |= {n.module.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module}
    assert not imported & {"requests", "sqlite3", "socket", "urllib", "http", "notifications", "broker", "data"}
    modules = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module}
    assert not any("vx" in m for m in modules), modules          # independent of the VX strategy
    names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)} | {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
    assert not names & {"place_order", "modify_order", "cancel_order", "send_order", "square_off", "order_id", "OrderApi"}
