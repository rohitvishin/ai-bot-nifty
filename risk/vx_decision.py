"""VX risk decision: hard gates, contract validation and the premium-based plan.

Replaces `risk_manager.decide` in the live path. The old function embeds the
opportunity-score and strategy-assessment gates of the previous strategy; none
of them exist here. The shared money/cost model and result types are reused
from `risk_manager` so persistence and alerts keep their shape.

Decision order:
  RISK gates     data quality -> market segment -> trading hours / last entry ->
                 daily limit -> expiry tradable
  VALIDATION     signal still fresh -> spot available -> 1-4 ATR stop clamp ->
                 contract passed evaluation -> same expiry -> executable ask ->
                 reliable delta -> positive premium stop
  RISK checks    spot drift (do not chase) -> costs/reward-risk -> per-trade loss
                 -> duplicate -> averaging down

PREMIUM PLAN (ESTIMATES, always labelled as such). The VX stop is an UNDERLYING
level. Premium risk is |delta| x (spot - stop) from the contract's feed delta,
capped at the ask; stop premium = ask - premium risk; target premium =
ask + 2 x premium risk. The target is therefore 2R of the PREMIUM risk, it is
never the index move multiplied into premium. No reliable delta, no ask or a
non-positive stop premium means the alert is BLOCKED with the reason recorded.

The module is pure decision logic: no broker, database or Telegram access and
no order methods of any kind.
"""
from __future__ import annotations

import dataclasses
import datetime as dt
import typing

from options.expiry import expiry_is_tradable, parse_clock
from risk.risk_manager import (
    SEGMENT_OPEN_STATUS,
    STATE_BUY_CE,
    STATE_BUY_PE,
    STATE_NO_TRADE,
    RiskPlan,
    RiskSettings,
    SignalDecision,
    SignalState,
    estimate_costs,
)
from strategy.vx import (
    BULLISH,
    FROZEN_SETTINGS,
    VXSettings,
    VXSignal,
    clamp_stop,
)

STRATEGY_NAME = "VX"
VALIDATION = "validation"
RISK = "risk"


@dataclasses.dataclass(frozen=True)
class VXRiskInputs:
    exchange_now: dt.datetime
    data_gate_allowed: bool
    data_gate_blocking: typing.Mapping[str, typing.Sequence[str]]
    segment_statuses: typing.Mapping[str, str]
    spot_ltp: float | None
    signal: VXSignal
    selection: typing.Any | None  # ContractSelection for the signal's option type
    active_expiry: dt.date
    signal_validity_seconds: float = 120.0


@dataclasses.dataclass(frozen=True)
class VXAssessment:
    """Decision plus the classified reasons used for the funnel counters."""

    decision: SignalDecision
    validation_reasons: tuple[str, ...]
    risk_reasons: tuple[str, ...]
    stop_level: float | None  # the clamped underlying invalidation actually used

    @property
    def actionable(self) -> bool:
        return self.decision.actionable


def _minutes(value: str) -> int:
    hours, minutes = value.split(":")
    return int(hours) * 60 + int(minutes)


def _finish(
    inputs: VXRiskInputs, settings: RiskSettings, trades_today: int,
    validation: list[str], risk: list[str], gates: dict[str, bool],
    plan: RiskPlan | None, key: str | None, stop_level: float | None,
    reasons: list[str],
) -> VXAssessment:
    signal = inputs.signal
    actionable = plan is not None and not validation and not risk
    state = (STATE_BUY_CE if signal.option_type == "CE" else STATE_BUY_PE) if actionable else STATE_NO_TRADE
    decision = SignalDecision(
        state=state,
        option_type=signal.option_type if actionable else None,
        decided_at=inputs.exchange_now,
        trading_date=inputs.exchange_now.date(),
        reasons=tuple(reasons),
        veto_reasons=tuple(validation + risk),
        wait_reasons=(),
        plan=plan if actionable else None,
        score_summary=(
            # The store's legacy score columns are NOT NULL; VX has no score, so they
            # carry explicit not-applicable sentinels. `strategy` is the source of truth.
            {"normalized_score": 0.0, "band": "NOT_APPLICABLE", "coverage_percent": 0.0,
             "scoring_version": None, "strategy": STRATEGY_NAME,
             "note": "VX has no opportunity score"}
            if actionable else {}
        ),
        setup_candidate_id=signal.signal_id,
        setup_type=f"VX_{signal.module}",
        contract_symbol=plan.trading_symbol if plan is not None else None,
        contract_instrument_key=plan.instrument_key if plan is not None else None,
        idempotency_key=key if actionable else None,
        trades_today=trades_today,
        max_daily_trades=settings.max_daily_trades,
        gates=dict(gates),
    )
    return VXAssessment(decision, tuple(validation), tuple(risk), stop_level)


def decide_vx(
    inputs: VXRiskInputs,
    state: SignalState,
    settings: RiskSettings,
    vx_settings: VXSettings = FROZEN_SETTINGS,
) -> VXAssessment:
    settings.validate()
    signal = inputs.signal
    now = inputs.exchange_now
    trades_today = state.trades_today(now.date())
    validation: list[str] = []
    risk: list[str] = []
    reasons: list[str] = []
    gates: dict[str, bool] = {}
    # ------------------------------------------------------------- risk gates
    gates["data_quality"] = bool(inputs.data_gate_allowed)
    if not inputs.data_gate_allowed:
        blocked = list(inputs.data_gate_blocking.items())
        sample = f" (e.g. {blocked[0][0]}: {blocked[0][1][0]})" if blocked else ""
        risk.append(f"data-quality gate blocked {len(blocked)} required instrument(s){sample}")
    segment_status = inputs.segment_statuses.get(settings.required_segment)
    gates["market_segment_open"] = segment_status == SEGMENT_OPEN_STATUS
    if segment_status is None:
        risk.append(
            f"feed has not reported a status for segment {settings.required_segment}; "
            "market state unknown"
        )
    elif segment_status != SEGMENT_OPEN_STATUS:
        risk.append(
            f"segment {settings.required_segment} status is {segment_status}, "
            f"not {SEGMENT_OPEN_STATUS}"
        )
    now_minutes = now.hour * 60 + now.minute
    in_hours = _minutes(settings.market_open) <= now_minutes < _minutes(settings.market_close)
    gates["trading_hours"] = in_hours
    if not in_hours:
        risk.append(
            f"outside configured trading hours ({settings.market_open}-{settings.market_close})"
        )
    elif now_minutes >= _minutes(settings.last_entry_time):
        gates["trading_hours"] = False
        risk.append(f"no new entries after {settings.last_entry_time} (configured last entry time)")
    gates["daily_limit"] = trades_today < settings.max_daily_trades
    if not gates["daily_limit"]:
        risk.append(
            f"daily trade limit reached: {trades_today} of {settings.max_daily_trades} used"
        )
    gates["expiry_tradable"] = expiry_is_tradable(
        inputs.active_expiry, now, parse_clock(settings.market_close)
    )
    if not gates["expiry_tradable"]:
        risk.append(
            f"active option expiry {inputs.active_expiry.isoformat()} is no longer tradable; "
            "the option universe must be rebuilt"
        )
    if risk:
        return _finish(inputs, settings, trades_today, validation, risk, gates, None, None, None, reasons)
    reasons.append("hard gates passed: data quality, segment open, hours, daily limit, expiry")
    # ------------------------------------------------------------- validation
    age = (now - signal.signal_time).total_seconds()
    gates["signal_fresh"] = age <= inputs.signal_validity_seconds
    if age < 0:
        validation.append("signal timestamp is in the future relative to the exchange clock")
    elif not gates["signal_fresh"]:
        validation.append(
            f"signal expired: {age:.0f}s old, validity {inputs.signal_validity_seconds:g}s"
        )
    spot = inputs.spot_ltp
    if spot is None or spot <= 0:
        validation.append("NIFTY spot price unavailable; risk cannot be sized")
    stop_level = None
    if spot is not None and spot > 0:
        stop_level = clamp_stop(spot, signal.stop_level, signal.atr, signal.direction, vx_settings)
        gates["stop_within_atr_clamp"] = stop_level is not None
        if stop_level is None:
            distance = abs(spot - signal.stop_level)
            validation.append(
                f"stop distance {distance:.1f} points is outside the frozen "
                f"{vx_settings.min_stop_atr:g}-{vx_settings.max_stop_atr:g} ATR clamp "
                f"(ATR {signal.atr:.1f}) or on the wrong side of the entry; signal skipped"
            )
    selection = inputs.selection
    contract = getattr(selection, "selected", None) if selection is not None else None
    if contract is None:
        validation.append("no option contract passed evaluation")
        if selection is not None:
            failed = [
                f"{a.trading_symbol}: {'; '.join(a.fail_reasons)}"
                for a in selection.considered if not a.passed
            ]
            validation.extend(failed[:2])
    else:
        if not contract.instrument_key:
            validation.append("selected contract has no verified instrument key")
        if contract.expiry != inputs.active_expiry:
            validation.append(
                f"contract expiry {contract.expiry.isoformat()} is not the active expiry "
                f"{inputs.active_expiry.isoformat()}"
            )
    ask = delta = None
    if contract is not None:
        ask = contract.metrics.get("ask")
        if ask is None or ask <= 0:
            validation.append("no executable ask price; entry reference undefined")
        delta = contract.metrics.get("delta")
        if delta is None or abs(float(delta)) <= 0:
            validation.append(
                "premium risk undefined: no reliable delta from the feed, so the option "
                "stop and 2R target cannot be computed (index points are never used as premium)"
            )
    if validation:
        return _finish(inputs, settings, trades_today, validation, risk, gates, None, None, stop_level, reasons)
    # ---------------------------------------------------------- premium plan
    bullish = signal.direction == BULLISH
    delta_abs = abs(float(delta))
    distance = (spot - stop_level) if bullish else (stop_level - spot)
    premium_risk = min(delta_abs * distance, float(ask))
    stop_premium = float(ask) - premium_risk
    if stop_premium <= 0:
        validation.append(
            "estimated stop-loss premium is zero: the whole premium would be at risk, so "
            "no premium stop can be defined"
        )
        return _finish(inputs, settings, trades_today, validation, risk, gates, None, None, stop_level, reasons)
    reward_points = settings.target_r_multiple * premium_risk
    target_premium = float(ask) + reward_points
    spot_target = spot + settings.target_r_multiple * distance if bullish else spot - settings.target_r_multiple * distance
    drift = abs(spot - signal.confirmation.close)
    gates["spot_drift"] = drift <= settings.max_spot_drift_points
    if not gates["spot_drift"]:
        risk.append(
            f"spot has moved {drift:.1f} points from the signal candle close "
            f"(limit {settings.max_spot_drift_points:g}); do not chase"
        )
    quantity = contract.lot_size * settings.lots
    risk_costs = estimate_costs(float(ask), stop_premium, quantity, settings)
    reward_costs = estimate_costs(float(ask), target_premium, quantity, settings)
    gross_risk, gross_reward = premium_risk * quantity, reward_points * quantity
    net_risk, net_reward = gross_risk + risk_costs, gross_reward - reward_costs
    if net_reward <= 0:
        risk.append("estimated net reward is not positive after costs")
        reward_risk = 0.0
    else:
        reward_risk = net_reward / net_risk if net_risk > 0 else 0.0
        if reward_risk < settings.min_reward_risk:
            risk.append(
                f"estimated reward/risk {reward_risk:.2f} after costs is below the minimum "
                f"{settings.min_reward_risk:g}"
            )
    if net_risk > settings.max_loss_per_trade:
        risk.append(
            f"estimated max loss {net_risk:.0f} exceeds the per-trade limit {settings.max_loss_per_trade:g}"
        )
    key = f"{now.date().isoformat()}:{signal.signal_id}:{contract.instrument_key}"
    gates["not_duplicate"] = not state.is_duplicate(key)
    if not gates["not_duplicate"]:
        risk.append("duplicate signal for this setup and contract")
    prior_entry = state.active_entry_reference(contract.instrument_key)
    gates["no_averaging_down"] = prior_entry is None
    if prior_entry is not None:
        risk.append(
            f"averaging down refused: ask {ask:g} is below the active entry reference {prior_entry:g} on this contract"
            if float(ask) < prior_entry else "an active signal already exists on this contract"
        )
    if risk:
        return _finish(inputs, settings, trades_today, validation, risk, gates, None, None, stop_level, reasons)
    plan = RiskPlan(
        option_type=signal.option_type,
        instrument_key=contract.instrument_key,
        trading_symbol=contract.trading_symbol,
        expiry=contract.expiry,
        strike=contract.strike,
        lot_size=contract.lot_size,
        lots=settings.lots,
        quantity=quantity,
        entry_reference_ask=float(ask),
        entry_zone_low=float(ask),
        entry_zone_high=float(ask) + settings.slippage_points,
        target_premium=target_premium,
        stop_loss_premium=stop_premium,
        spot_at_decision=float(spot),
        spot_invalidation=float(stop_level),
        spot_target=float(spot_target),
        exit_logic=(
            f"VX {signal.module}: exit if NIFTY trades through {stop_level:,.1f} (underlying "
            f"invalidation), or the option bid reaches the stop or target premium"
        ),
        delta_used=delta_abs,
        premium_at_invalidation_estimate=stop_premium,
        premium_risk_points_estimate=premium_risk,
        premium_reward_points_estimate=reward_points,
        gross_risk_estimate=gross_risk,
        gross_reward_estimate=gross_reward,
        cost_estimate_risk_scenario=risk_costs,
        cost_estimate_reward_scenario=reward_costs,
        net_risk_estimate=net_risk,
        net_reward_estimate=net_reward,
        reward_risk_estimate=reward_risk,
        required_underlying_move=None,
        required_move_basis=None,
        room_points=None,
        room_ratio=None,
        assumptions=(
            "ESTIMATE: stop premium = ask - |delta| x (spot - VX stop); gamma and IV changes ignored",
            f"ESTIMATE: target premium = ask + {settings.target_r_multiple:g} x the premium risk "
            "(2R of the option premium, not the index move)",
            f"ESTIMATE: costs = brokerage {settings.brokerage_per_order:g}/order x2, fees "
            f"{settings.fees_percent:g}% of turnover, slippage {settings.slippage_points:g} points per side",
            f"ESTIMATE: sized for {settings.lots} lot(s) of {contract.lot_size}",
            "Entry zone starts at the ask; do not chase above the zone high",
        ),
        cautions=tuple(contract.cautions),
    )
    reasons.append(
        f"VX {signal.module} {signal.direction}: premium plan built (delta {delta_abs:.2f}, "
        f"reward/risk after costs {reward_risk:.2f})"
    )
    return _finish(inputs, settings, trades_today, validation, risk, gates, plan, key, stop_level, reasons)
