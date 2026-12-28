"""Regression from the 2026-12-22 zero-signal audit, on REAL Upstox data.

Fixture `nifty_2026-12-22.json` holds real index candles (1m/5m/15m, plus the six
prior sessions used as seeds) and real per-minute premium/volume/OI of four expiry
day PE strikes. Bid/ask, depth and Greeks are NOT in historical data; they are
assumed here and flagged as such below.

What this pins down:
- the strategy layer DOES produce clean setups on that day (it was not blanket
  over-restrictive), and still rejects the exhausted / no-room / reclaimed ones;
- contract selection anchored to the discovery-time ATM (25,550, captured the
  night before) could only pick contracts 150-210 points in the money and so
  never produced a BUY; anchored to the live ATM the full stack does produce a
  BUY_PE at 14:23-14:25 while earlier clean windows are stopped by the room-to-
  target gate and the reward/risk gate (both pre-existing or intended).
"""
from __future__ import annotations

import dataclasses
import datetime as dt
import json
import pathlib
from dataclasses import dataclass
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from broker.instruments import current_atm_strike
from config import load_config
from data.candle_builder import Candle
from features.technical import build_price_features
from features.volatility import build_volatility_features
from intelligence.directional_engine import DirectionalSetupEngine
from intelligence.market_regime import MarketRegimeClassifier, RegimeInputs, thresholds_from_config
from intelligence.mtf_context import HigherTimeframeSeeds
from intelligence.opportunity_scoring import (
    build_scoring_contexts,
    score_opportunity,
    scoring_settings_from_config,
)
from intelligence.setup_schema import setup_thresholds_from_config
from intelligence.strategy_assessment import assess_candidate, build_market_context
from intelligence.strategy_settings import strategy_settings_from_config
from options.contract_selector import select_contract
from options.option_evaluator import ContractQuoteView, option_settings_from_config
from risk.risk_manager import RiskInputs, decide, risk_settings_from_config
from signals.signal_manager import InMemorySignalState

ZONE = ZoneInfo("Asia/Kolkata")
KEY = "NSE_INDEX|Nifty 50"
MINUTE = dt.timedelta(minutes=1)
EXPIRY = dt.date(2026, 12, 22)
FIXTURE = json.loads(
    (pathlib.Path(__file__).parent / "fixtures" / "nifty_2026-12-22.json").read_text()
)
CONFIG = load_config(env={
    "UPSTOX_ACCESS_TOKEN": "t", "TELEGRAM_BOT_TOKEN": "t", "TELEGRAM_CHAT_ID": "1",
})
STALE_ATM = 25550.0  # ATM captured when the engine started at 23:25 the night before
STALE_ATM_STRIKES = ("PE25550", "PE25500")
UNIVERSE = SimpleNamespace(atm_strike=STALE_ATM, strike_interval=50.0)


def live_strikes(spot: float):
    atm, _ = current_atm_strike(UNIVERSE, spot)
    return atm, (f"PE{int(atm)}", f"PE{int(atm) - 50}")


def candles(rows, minutes):
    return [
        Candle(KEY, f"{minutes}m", dt.datetime.fromisoformat(ts), o, h, l, c, None, True, minutes, minutes)
        for ts, o, h, l, c in rows
    ]


M1, M5, M15 = candles(FIXTURE["m1"], 1), candles(FIXTURE["m5"], 5), candles(FIXTURE["m15"], 15)
SEEDS = HigherTimeframeSeeds()
SEEDS.seed("5m", candles(FIXTURE["seed5"], 5), "fixture",
           {dt.date.fromisoformat(k): v for k, v in FIXTURE["session_closes"].items()})
SEEDS.seed("15m", candles(FIXTURE["seed15"], 15), "fixture")
SETUP_ENGINE = DirectionalSetupEngine(setup_thresholds_from_config(CONFIG))
STRATEGY = strategy_settings_from_config(CONFIG)
PLAIN = dataclasses.replace(STRATEGY, leg_max_retracement=0.0)  # pre-fix leg start: a retest restarts the leg


@dataclass(frozen=True)
class Step:
    now: dt.datetime
    candles: list
    price: dict
    volatility: dict
    regime: object
    spot: float
    candidates: list
    assessments: dict
    strategy: object = None


def replay(hhmm: str, strategy=STRATEGY) -> Step:
    hour, minute = (int(x) for x in hhmm.split(":"))
    now = dt.datetime(2026, 12, 22, hour, minute, 5, tzinfo=ZONE)
    done = [c for c in M1 if c.start + MINUTE <= now]
    closes = [float(c.close) for c in done]
    price = build_price_features(done)
    volatility = build_volatility_features(closes)
    regime = MarketRegimeClassifier(thresholds_from_config(CONFIG)).evaluate(
        RegimeInputs.from_parts(closes=closes, price_features=price, volatility_features=volatility))
    atr = float(price["atr"].value)
    ema20 = float(price["ema20"].value)
    live5 = [c for c in M5 if c.start + 5 * MINUTE <= now]
    live15 = [c for c in M15 if c.start + 15 * MINUTE <= now]
    ctx = build_market_context(SEEDS, live5, live15, done, atr, now, strategy, "09:15")
    spot = float(done[-1].close)
    candidates = SETUP_ENGINE.evaluate(done, None, now)
    assessments = {}
    for candidate in candidates:
        option_type = "CE" if candidate.direction == "BULLISH" else "PE"
        assessments.setdefault(option_type, assess_candidate(
            option_type, candidate, ctx, spot, atr, ema20, done, None, now, dt.time(9, 15), strategy))
    return Step(now, done, price, volatility, regime, spot, candidates, assessments, strategy)


def contract(name: str):
    info = FIXTURE["options"][name]
    strike = float(name[2:])
    return SimpleNamespace(
        instrument_key=info["instrument_key"], trading_symbol=info["trading_symbol"],
        expiry=EXPIRY, strike=strike, option_type="PE", lot_size=int(info["lot_size"]),
    )


def quote_view(name: str, hhmm: str, spot: float) -> ContractQuoteView:
    """REAL: premium, volume, OI. ASSUMED: 0.3 point spread, 650 lots of depth, Greeks, prior LTP."""
    candle = FIXTURE["options"][name]["candles"][hhmm]
    ltp = float(candle["c"])
    strike = float(name[2:])
    itm = strike - spot
    delta = -0.99 if itm > 100 else -0.55   # deep ITM carries almost no time value
    return ContractQuoteView(
        instrument_key=FIXTURE["options"][name]["instrument_key"], ltp=ltp,
        bid_price=round(ltp - 0.15, 2), ask_price=round(ltp + 0.15, 2), bid_qty=650, ask_qty=650,
        volume_today=int(candle["volume"]), oi=float(candle["oi"]),
        greeks={"delta": delta, "gamma": 0.004, "theta": -8.0, "vega": 4.0, "rho": 0.1},
        iv=0.14, age_seconds=1.0, prior_ltp=ltp - 0.6,
    )


def selection_for(step: Step, atm: float, names):
    # the fixture's per-minute premiums are keyed by the minute that just completed
    key = f"{step.now.hour:02d}:{step.now.minute - 1:02d}"
    views = {FIXTURE["options"][n]["instrument_key"]: quote_view(n, key, step.spot) for n in names}
    contracts = [contract(n) for n in names]
    return select_contract(
        step.candidates[0], contracts, atm, 50.0, EXPIRY, views, step.now,
        option_settings_from_config(CONFIG),
    )


def assumed_chain():
    """ASSUMED, moderately supportive participation for a falling market: put premiums
    mostly rising, more put than call volume, no OI change reading."""
    def row(kind, premium_change, volume_change):
        return SimpleNamespace(option_type=kind, premium_change=premium_change,
                               oi_change=None, volume_change=volume_change)
    rows = [row("PE", 1.0, 300) for _ in range(4)] + [row("PE", -1.0, 300) for _ in range(2)]
    rows += [row("CE", -1.0, 200) for _ in range(6)]
    return SimpleNamespace(strikes=tuple(rows))


def decision_for(step: Step, selection):
    snapshot = SimpleNamespace(price=step.price, volatility=step.volatility, chain=assumed_chain())
    scores = {}
    for direction in ("CE", "PE"):
        scores[direction] = score_opportunity(
            config=scoring_settings_from_config(CONFIG),
            **build_scoring_contexts(
                direction, snapshot, step.regime, step.candidates, step.spot,
                assessment=step.assessments.get(direction),
                selection=selection if direction == "PE" else None,
                strategy_settings=step.strategy,
            ))
    decision = decide(
        RiskInputs(
            exchange_now=step.now, data_gate_allowed=True, data_gate_blocking={},
            segment_statuses={"NSE_FO": "NORMAL_OPEN"}, spot_ltp=step.spot,
            candidates=step.candidates, scores=scores, selections={"PE": selection},
            active_expiry=EXPIRY, assessments=step.assessments,
        ),
        InMemorySignalState(), risk_settings_from_config(CONFIG),
    )
    return decision, scores


# ------------------------------------------------------------------ the strategy layer
def test_real_data_replay_is_consistent_with_the_recorded_day():
    assert len(M1) == 316 and M1[0].start.strftime("%H:%M") == "09:15"
    assert len(SEEDS.merged("5m", [])) == 450 and len(SEEDS.merged("15m", [])) == 150
    assert FIXTURE["session_closes"]["2026-12-21"] == 25562.55  # official close, not a candle close


@pytest.mark.parametrize("hhmm", ["11:25", "12:17", "14:23"])
def test_clean_bearish_setups_pass_every_strategy_gate_on_the_real_day(hhmm):
    step = replay(hhmm)
    assessment = step.assessments["PE"]
    assert step.candidates and step.candidates[0].direction == "BEARISH"
    assert assessment.mtf.permitted and assessment.mtf.alignment in ("STRONG", "PARTIAL")
    assert not assessment.hard_rejects and not assessment.critical_missing
    # the move that had already happened is 40-60 points; the retest no longer restarts the leg
    assert assessment.leg.maturity == "MATURE" and assessment.leg.leg_move_points >= 40.0
    assert assessment.room.available and assessment.room.room_ratio >= 1.0


@pytest.mark.parametrize("hhmm", ["11:25", "12:17", "14:23"])
def test_plain_zigzag_called_these_same_windows_fresh_or_developing(hhmm):
    """Documents the pre-fix reading (leg 'started' at the retest low)."""
    leg = replay(hhmm, PLAIN).assessments["PE"].leg
    assert leg.maturity in ("FRESH", "DEVELOPING")
    assert leg.leg_move_points < 15.0


@pytest.mark.parametrize("hhmm", ["11:13", "12:22"])
def test_exhausted_or_reclaimed_setups_are_still_rejected_on_the_real_day(hhmm):
    assessment = replay(hhmm).assessments["PE"]
    assert assessment.hard_rejects
    assert any(
        word in " ".join(assessment.hard_rejects)
        for word in ("leg exhausted", "insufficient room", "reclaimed")
    )


# ------------------------------------------------------- contract selection (the defect)
def test_stale_atm_anchor_selects_only_deep_itm_contracts_and_never_buys():
    step = replay("14:23")
    selection = selection_for(step, STALE_ATM, STALE_ATM_STRIKES)
    assert selection.selected is None
    reasons = " ".join(" ".join(a.fail_reasons) for a in selection.considered)
    assert "|delta|" in reasons and "outside" in reasons
    decision, scores = decision_for(step, selection)
    assert decision.state == "WAIT"        # not a veto: the option group is simply missing
    assert "option_contract_quality" in scores["PE"].critical_missing
    assert "critical score inputs unavailable: option_contract_quality" in " ".join(decision.wait_reasons)
    assert "no contract" not in " ".join(decision.veto_reasons)


def test_deep_itm_strikes_carry_almost_no_time_value_in_the_real_data():
    """Why the Greeks were out of range: premium was essentially intrinsic value."""
    step = replay("14:23")
    for name in STALE_ATM_STRIKES:
        premium = float(FIXTURE["options"][name]["candles"]["14:22"]["c"])
        intrinsic = float(name[2:]) - step.spot
        assert intrinsic > 140 and abs(premium - intrinsic) < 10


def test_live_atm_anchor_selects_a_liquid_contract_and_the_signal_is_eligible():
    step = replay("14:23", PLAIN)
    atm, names = live_strikes(step.spot)
    assert atm == 25350.0                              # spot ~25,352 -> ATM 25,350
    selection = selection_for(step, atm, names)
    assert selection.selected is not None and selection.selected.strike == 25350.0
    decision, scores = decision_for(step, selection)
    assert decision.state == "BUY_PE", (decision.veto_reasons, decision.wait_reasons)
    plan = decision.plan
    assert plan.stop_loss_premium < plan.entry_reference_ask < plan.target_premium
    assert plan.spot_invalidation > step.spot            # a put is invalidated by a rise
    assert scores["PE"].normalized_score >= 75.0 and scores["PE"].data_confidence >= 70.0
    assert plan.required_underlying_move and plan.room_ratio is not None
    assert plan.reward_risk_estimate >= 1.3


@pytest.mark.parametrize("hhmm, expected", [
    ("12:17", "insufficient room for the option target"),   # next support (session low) 16 pts away
    ("12:18", "reward/risk"),                                # 8.6 point stop: fixed costs dominate
    ("11:25", "reward/risk"),
])
def test_earlier_clean_windows_are_stopped_by_later_gates_not_by_the_selection(hhmm, expected):
    step = replay(hhmm, PLAIN)
    atm, names = live_strikes(step.spot)
    selection = selection_for(step, atm, names)
    assert selection.selected is not None             # a valid contract existed
    decision, _ = decision_for(step, selection)
    assert decision.state == "NO_TRADE" and expected in " ".join(decision.veto_reasons)


def test_current_atm_follows_the_spot_and_falls_back_without_one():
    universe = SimpleNamespace(atm_strike=25550.0, strike_interval=50.0)
    assert current_atm_strike(universe, 25264.1) == (25250.0, True)
    assert current_atm_strike(universe, 25610.0) == (25600.0, True)
    assert current_atm_strike(universe, None) == (25550.0, False)
    assert current_atm_strike(universe, 0.0) == (25550.0, False)


def test_engine_loop_selects_contracts_around_the_live_atm_not_the_discovery_atm():
    source = (pathlib.Path(__file__).parent.parent / "main.py").read_text()
    assert "atm_strike=universe.atm_strike" not in source
    assert "instruments.current_atm_strike(universe, last_close)" in source


def test_coverage_note_warns_when_the_live_atm_leaves_the_monitored_strikes():
    from broker.instruments import coverage_note
    contracts = tuple(SimpleNamespace(strike=float(s)) for s in range(24800, 26301, 50))
    universe = SimpleNamespace(monitored_contracts=contracts, strike_interval=50.0, atm_strike=25550.0)
    assert coverage_note(universe, 25350.0, (0, 1)) is None
    note = coverage_note(universe, 24800.0, (0, 1))  # needs 24750, below the range
    assert note and "outside the monitored range" in note and "restart" in note
    assert coverage_note(SimpleNamespace(monitored_contracts=(), strike_interval=50.0), 25000.0, (0, 1)) is None


@pytest.mark.parametrize("hhmm", ["11:25", "12:17", "14:23", "14:25"])
def test_with_the_retracement_leg_start_clean_windows_still_select_a_contract_but_score_fair(hhmm):
    """MATURE legs carry a score penalty: the setup is no longer alert-grade, and nothing is vetoed."""
    step = replay(hhmm)
    atm, names = live_strikes(step.spot)
    selection = selection_for(step, atm, names)
    assert selection.selected is not None
    decision, scores = decision_for(step, selection)
    assert not scores["PE"].critical_missing
    assert decision.state == "WAIT" and not decision.veto_reasons
    assert "does not reach the alert threshold" in " ".join(decision.wait_reasons)
    assert 60.0 <= scores["PE"].normalized_score < 75.0
