"""Risk manager and final signal decision (Phase 9).

Decision order (guide section 2): data validation -> market/feed state ->
trading hours -> daily limit -> directional candidate -> opportunity score
qualification -> option contract -> trade plan and premium risk -> duplicate
and averaging-down checks -> final state.

Final states:
- BUY_CE / BUY_PE: every gate passed and a complete risk plan exists.
- NO_TRADE: at least one HARD veto fired (data quality, feed segment closed,
  trading hours, daily limit, invalid/failed contract, undefined or
  unacceptable risk, duplicate, averaging down).
- WAIT: hard gates pass but the opportunity is not ready (no candidate yet,
  score below threshold or coverage, or conflicting directions).

Rules honoured:
- A score only qualifies a candidate for further checks. It never bypasses
  a hard gate, and hard gates are evaluated before any score is consulted.
- No actionable signal without an entry reference, invalidation level and
  exit logic.
- Premium risk is ESTIMATED from the contract's feed-supplied delta and the
  spot distance to invalidation, not proxied by the spot stop. If delta is
  unreliable the risk is undefined and the trade is vetoed. All cost and
  slippage figures are configurable assumptions and are labelled estimates.
- Averaging-down and duplicate signals on the same contract are vetoed.
- The module is pure decision logic: no broker, database or Telegram access,
  and no order methods of any kind. It only reads the injected signal state.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import typing
from dataclasses import dataclass, field

from intelligence.market_structure import underlying_move_for_premium_gain
from options.expiry import expiry_is_tradable, parse_clock

STATE_BUY_CE = "BUY_CE"
STATE_BUY_PE = "BUY_PE"
STATE_WAIT = "WAIT"
STATE_NO_TRADE = "NO_TRADE"

SEGMENT_OPEN_STATUS = "NORMAL_OPEN"

_CE = "CE"
_PE = "PE"


@dataclass(frozen=True)
class RiskSettings:
    market_open: str = "09:15"
    market_close: str = "15:30"
    last_entry_time: str = "15:00"
    max_daily_trades: int = 2
    required_segment: str = "NSE_FO"
    lots: int = 1
    target_r_multiple: float = 2.0
    min_reward_risk: float = 1.3
    max_loss_per_trade: float = 5000.0
    brokerage_per_order: float = 20.0
    fees_percent: float = 0.1
    slippage_points: float = 0.5
    max_spot_drift_points: float = 25.0
    room_target_fraction: float = 0.6
    room_buffer_atr: float = 0.25

    def validate(self) -> None:
        if self.max_daily_trades < 0:
            raise ValueError("max_daily_trades must be non-negative")
        if self.lots < 1:
            raise ValueError("lots must be at least 1")
        if self.target_r_multiple <= 0 or self.min_reward_risk <= 0:
            raise ValueError("target multiple and minimum reward/risk must be positive")
        if self.max_loss_per_trade <= 0:
            raise ValueError("max_loss_per_trade must be positive")
        if min(self.brokerage_per_order, self.fees_percent, self.slippage_points) < 0:
            raise ValueError("cost assumptions must be non-negative")
        if self.max_spot_drift_points <= 0:
            raise ValueError("max_spot_drift_points must be positive")


def risk_settings_from_config(config: typing.Any) -> RiskSettings:
    risk = config.risk
    settings = RiskSettings(
        market_open=str(config.trading.market_open),
        market_close=str(config.trading.market_close),
        last_entry_time=str(risk.last_entry_time),
        max_daily_trades=int(config.trading.max_daily_trades),
        required_segment=str(risk.required_segment),
        lots=int(risk.lots),
        target_r_multiple=float(risk.target_r_multiple),
        min_reward_risk=float(risk.min_reward_risk),
        max_loss_per_trade=float(risk.max_loss_per_trade),
        brokerage_per_order=float(risk.brokerage_per_order),
        fees_percent=float(risk.fees_percent),
        slippage_points=float(risk.slippage_points),
        max_spot_drift_points=float(risk.max_spot_drift_points),
        room_target_fraction=float(config.strategy.room_target_fraction),
        room_buffer_atr=float(config.strategy.room_buffer_atr),
    )
    settings.validate()
    return settings


class SignalState(typing.Protocol):
    """Read-only view of signal history; persistence arrives in Phase 10."""

    def trades_today(self, trading_date: dt.date) -> int: ...

    def is_duplicate(self, idempotency_key: str) -> bool: ...

    def active_entry_reference(self, instrument_key: str) -> float | None: ...


@dataclass(frozen=True)
class RiskInputs:
    exchange_now: dt.datetime
    data_gate_allowed: bool
    data_gate_blocking: typing.Mapping[str, typing.Sequence[str]]
    segment_statuses: typing.Mapping[str, str]
    spot_ltp: float | None
    candidates: typing.Sequence[typing.Any]
    scores: typing.Mapping[str, typing.Any]  # "CE"/"PE" -> OpportunityScore
    selections: typing.Mapping[str, typing.Any]  # "CE"/"PE" -> ContractSelection
    active_expiry: dt.date
    # "CE"/"PE" -> StrategyAssessment. None means the strategy-context layer is
    # not wired (legacy callers); a mapping enforces it, and a candidate with no
    # assessment then waits instead of passing unchecked.
    assessments: typing.Mapping[str, typing.Any] | None = None


@dataclass(frozen=True)
class RiskPlan:
    """Trade plan for an actionable signal. Money values are ESTIMATES."""

    option_type: str
    instrument_key: str
    trading_symbol: str
    expiry: dt.date
    strike: float
    lot_size: int
    lots: int
    quantity: int
    entry_reference_ask: float
    entry_zone_low: float
    entry_zone_high: float
    target_premium: float
    stop_loss_premium: float
    spot_at_decision: float
    spot_invalidation: float
    spot_target: float
    exit_logic: str
    delta_used: float
    premium_at_invalidation_estimate: float
    premium_risk_points_estimate: float
    premium_reward_points_estimate: float
    gross_risk_estimate: float
    gross_reward_estimate: float
    cost_estimate_risk_scenario: float
    cost_estimate_reward_scenario: float
    net_risk_estimate: float
    net_reward_estimate: float
    reward_risk_estimate: float
    assumptions: tuple[str, ...]
    cautions: tuple[str, ...]
    required_underlying_move: float | None = None
    required_move_basis: str | None = None
    room_points: float | None = None
    room_ratio: float | None = None


@dataclass(frozen=True)
class SignalDecision:
    state: str
    option_type: str | None
    decided_at: dt.datetime
    trading_date: dt.date
    reasons: tuple[str, ...]
    veto_reasons: tuple[str, ...]
    wait_reasons: tuple[str, ...]
    plan: RiskPlan | None
    score_summary: dict[str, typing.Any]
    setup_candidate_id: str | None
    setup_type: str | None
    contract_symbol: str | None
    contract_instrument_key: str | None
    idempotency_key: str | None
    trades_today: int
    max_daily_trades: int
    gates: dict[str, bool] = field(default_factory=dict)
    assessment: typing.Any = None  # StrategyAssessment of the chosen direction

    @property
    def actionable(self) -> bool:
        return self.state in (STATE_BUY_CE, STATE_BUY_PE)


def _minutes(value: str) -> int:
    hours, minutes = value.split(":")
    return int(hours) * 60 + int(minutes)


def estimate_costs(
    entry_price: float, exit_price: float, quantity: int, settings: RiskSettings
) -> float:
    """Brokerage + fees + slippage for one round trip (ESTIMATE)."""
    brokerage = 2.0 * settings.brokerage_per_order
    fees = settings.fees_percent / 100.0 * (entry_price + exit_price) * quantity
    slippage = 2.0 * settings.slippage_points * quantity
    return brokerage + fees + slippage


def decide(
    inputs: RiskInputs, state: SignalState, settings: RiskSettings
) -> SignalDecision:
    settings.validate()
    now = inputs.exchange_now
    trading_date = now.date()
    trades_today = state.trades_today(trading_date)
    reasons: list[str] = []
    vetoes: list[str] = []
    waits: list[str] = []
    gates: dict[str, bool] = {}

    # ------------------------------------------------------ global hard gates
    gates["data_quality"] = bool(inputs.data_gate_allowed)
    if not inputs.data_gate_allowed:
        blocked = list(inputs.data_gate_blocking.items())
        sample = (
            f" (e.g. {blocked[0][0]}: {blocked[0][1][0]})" if blocked else ""
        )
        vetoes.append(
            f"data-quality gate blocked {len(blocked)} required instrument(s)"
            f"{sample}"
        )

    segment_status = inputs.segment_statuses.get(settings.required_segment)
    gates["market_segment_open"] = segment_status == SEGMENT_OPEN_STATUS
    if segment_status is None:
        vetoes.append(
            f"feed has not reported a status for segment {settings.required_segment}; "
            "market state unknown"
        )
    elif segment_status != SEGMENT_OPEN_STATUS:
        vetoes.append(
            f"segment {settings.required_segment} status is {segment_status}, "
            f"not {SEGMENT_OPEN_STATUS}"
        )

    now_minutes = now.hour * 60 + now.minute
    in_hours = _minutes(settings.market_open) <= now_minutes < _minutes(settings.market_close)
    gates["trading_hours"] = in_hours
    if not in_hours:
        vetoes.append(
            f"outside configured trading hours ({settings.market_open}-"
            f"{settings.market_close})"
        )
    elif now_minutes >= _minutes(settings.last_entry_time):
        gates["trading_hours"] = False
        vetoes.append(
            f"no new entries after {settings.last_entry_time} (configured last entry time)"
        )

    gates["daily_limit"] = trades_today < settings.max_daily_trades
    if not gates["daily_limit"]:
        vetoes.append(
            f"daily trade limit reached: {trades_today} of "
            f"{settings.max_daily_trades} used"
        )

    # Defence in depth: the universe manager keeps the active expiry current, but
    # no signal may ever be built on an expiry that has stopped trading.
    gates["expiry_tradable"] = expiry_is_tradable(
        inputs.active_expiry, now, parse_clock(settings.market_close)
    )
    if not gates["expiry_tradable"]:
        vetoes.append(
            f"active option expiry {inputs.active_expiry.isoformat()} is no longer "
            "tradable; the option universe must be rebuilt"
        )
    chosen_expiries = {
        getattr(getattr(selection, "selected", None), "expiry", None)
        for selection in inputs.selections.values()
    } - {None}
    gates["ce_pe_same_expiry"] = len(chosen_expiries) <= 1
    if not gates["ce_pe_same_expiry"]:
        vetoes.append(
            "CE and PE selections use different expiries "
            f"({sorted(e.isoformat() for e in chosen_expiries)}); refusing to trade"
        )

    if vetoes:
        return _decision(
            STATE_NO_TRADE, None, inputs, reasons, vetoes, waits, None, {},
            None, None, None, None, None, trades_today, settings, gates,
        )
    reasons.append("hard gates passed: data quality, segment open, hours, daily limit")

    # ------------------------------------------- per-direction evaluation
    first_by_direction: dict[str, typing.Any] = {}
    for candidate in inputs.candidates:
        wanted = _CE if candidate.direction == "BULLISH" else _PE
        first_by_direction.setdefault(wanted, candidate)
    if not first_by_direction:
        waits.append("no directional setup candidate is active")
        return _decision(
            STATE_WAIT, None, inputs, reasons, vetoes, waits, None, {},
            None, None, None, None, None, trades_today, settings, gates,
        )

    buys: list[tuple[str, RiskPlan, typing.Any, typing.Any]] = []
    direction_vetoes: dict[str, list[str]] = {}
    direction_waits: dict[str, list[str]] = {}
    for option_type, candidate in first_by_direction.items():
        outcome = _evaluate_candidate(
            option_type, candidate, inputs, state, settings
        )
        if outcome["plan"] is not None:
            buys.append((option_type, outcome["plan"], candidate, outcome["score"]))
        if outcome["vetoes"]:
            direction_vetoes[option_type] = outcome["vetoes"]
        if outcome["waits"]:
            direction_waits[option_type] = outcome["waits"]

    for option_type, lines in direction_vetoes.items():
        vetoes.extend(f"{option_type}: {line}" for line in lines)
    for option_type, lines in direction_waits.items():
        waits.extend(f"{option_type}: {line}" for line in lines)

    if len(buys) > 1:
        waits.append(
            "conflicting CE and PE opportunities passed simultaneously; "
            "standing aside rather than choosing a side"
        )
        return _decision(
            STATE_WAIT, None, inputs, reasons, vetoes, waits, None, {},
            None, None, None, None, None, trades_today, settings, gates,
        )
    if len(buys) == 1:
        option_type, plan, candidate, score = buys[0]
        key = f"{trading_date.isoformat()}:{candidate.candidate_id}:{plan.instrument_key}"
        reasons.append(
            f"all checks passed for {option_type}: score "
            f"{score.normalized_score:g} ({score.band}), reward/risk estimate "
            f"{plan.reward_risk_estimate:.2f}"
        )
        decision = _decision(
            STATE_BUY_CE if option_type == _CE else STATE_BUY_PE,
            option_type, inputs, reasons, [], [], plan,
            _score_summary(score), candidate.candidate_id, candidate.setup_type,
            plan.trading_symbol, plan.instrument_key, key,
            trades_today, settings, gates,
        )
        if inputs.assessments is not None:
            decision = dataclasses.replace(
                decision, assessment=inputs.assessments.get(option_type)
            )
        return decision
    state_name = STATE_WAIT if waits else STATE_NO_TRADE
    return _decision(
        state_name, None, inputs, reasons, vetoes, waits, None, {},
        None, None, None, None, None, trades_today, settings, gates,
    )


def _score_summary(score: typing.Any) -> dict[str, typing.Any]:
    return {
        "normalized_score": score.normalized_score,
        "band": score.band,
        "coverage_percent": score.coverage_percent,
        "signal_quality": score.normalized_score,
        "data_confidence": score.coverage_percent,
        "scoring_version": score.scoring_version,
        "note": "evidence ranking, not a probability of profit",
    }


def _decision(
    state, option_type, inputs, reasons, vetoes, waits, plan, score_summary,
    candidate_id, setup_type, symbol, instrument_key, key, trades_today,
    settings, gates,
) -> SignalDecision:
    return SignalDecision(
        state=state,
        option_type=option_type,
        decided_at=inputs.exchange_now,
        trading_date=inputs.exchange_now.date(),
        reasons=tuple(reasons),
        veto_reasons=tuple(vetoes),
        wait_reasons=tuple(waits),
        plan=plan,
        score_summary=score_summary,
        setup_candidate_id=candidate_id,
        setup_type=setup_type,
        contract_symbol=symbol,
        contract_instrument_key=instrument_key,
        idempotency_key=key,
        trades_today=trades_today,
        max_daily_trades=settings.max_daily_trades,
        gates=dict(gates),
    )


def _evaluate_candidate(
    option_type: str,
    candidate: typing.Any,
    inputs: RiskInputs,
    state: SignalState,
    settings: RiskSettings,
) -> dict[str, typing.Any]:
    vetoes: list[str] = []
    waits: list[str] = []
    result: dict[str, typing.Any] = {
        "plan": None, "vetoes": vetoes, "waits": waits, "score": None,
    }
    now = inputs.exchange_now

    # ----- strategy context: rejections and missing critical inputs.
    assessment = None
    if inputs.assessments is not None:
        assessment = inputs.assessments.get(option_type)
        if assessment is None:
            waits.append("no strategy assessment for this direction")
            return result
        if assessment.hard_rejects:
            vetoes.extend(assessment.hard_rejects)
            return result
        if assessment.critical_missing:
            waits.append(
                "critical inputs unavailable: " + ", ".join(assessment.critical_missing)
                + "; not eligible until they are available"
            )
            return result

    # ----- score qualification (qualifies only; never overrides a gate).
    score = inputs.scores.get(option_type)
    result["score"] = score
    if score is None:
        waits.append("no opportunity score available")
        return result
    critical = list(getattr(score, "critical_missing", ()) or ())
    if critical:
        waits.append(
            "critical score inputs unavailable: " + ", ".join(critical)
            + "; not eligible until they are available"
        )
        return result
    if not score.coverage_sufficient:
        waits.append(
            f"data confidence {score.coverage_percent:g}% is below the minimum"
        )
        return result
    if not score.alert_eligible_by_score:
        waits.append(
            f"signal quality {score.normalized_score:g} ({score.band}) does "
            "not reach the alert threshold"
        )
        return result

    # ----- setup candidate completeness.
    if candidate.is_expired_as_of(now):
        vetoes.append("setup candidate has expired")
        return result
    exit_logic = (getattr(candidate, "exit_logic", "") or "").strip()
    if not exit_logic:
        vetoes.append("setup lacks exit logic; no actionable signal without it")
    invalidation = getattr(candidate, "invalidation_level", None)
    if invalidation is None:
        vetoes.append("setup lacks an invalidation level")
    if getattr(candidate, "entry_trigger", None) is None:
        vetoes.append("setup lacks an entry trigger")
    if vetoes:
        return result

    # ----- contract.
    selection = inputs.selections.get(option_type)
    if selection is None or selection.selected is None:
        vetoes.append("no option contract passed evaluation")
        if selection is not None:
            failed = [
                f"{a.trading_symbol}: {'; '.join(a.fail_reasons)}"
                for a in selection.considered if not a.passed
            ]
            vetoes.extend(failed[:2])
        return result
    contract = selection.selected
    if not contract.instrument_key:
        vetoes.append("selected contract has no verified instrument key")
        return result
    if contract.expiry != inputs.active_expiry:
        vetoes.append(
            f"contract expiry {contract.expiry.isoformat()} is not the active "
            f"expiry {inputs.active_expiry.isoformat()}"
        )
        return result

    ask = contract.metrics.get("ask")
    spot = inputs.spot_ltp
    if ask is None or ask <= 0:
        vetoes.append("no executable ask price; entry reference undefined")
        return result
    if spot is None or spot <= 0:
        vetoes.append("NIFTY spot price unavailable; risk cannot be sized")
        return result

    bullish = option_type == _CE
    distance = (spot - invalidation) if bullish else (invalidation - spot)
    if distance <= 0:
        vetoes.append(
            f"spot {spot:g} is already beyond the invalidation level "
            f"{invalidation:g}; setup invalid"
        )
        return result
    drift = abs(spot - float(candidate.entry_trigger))
    if drift > settings.max_spot_drift_points:
        vetoes.append(
            f"spot has moved {drift:.1f} points from the entry trigger "
            f"(limit {settings.max_spot_drift_points:g}); do not chase"
        )
        return result

    delta = contract.metrics.get("delta")
    if delta is None or abs(float(delta)) <= 0:
        vetoes.append(
            "premium risk undefined: no reliable delta from the feed, so the "
            "option stop cannot be estimated (spot stop is not a proxy)"
        )
        return result
    delta_abs = abs(float(delta))

    # ----- premium risk plan (ESTIMATES).
    lots = settings.lots
    quantity = contract.lot_size * lots
    risk_points = min(delta_abs * distance, float(ask))
    premium_at_invalidation = float(ask) - risk_points
    if premium_at_invalidation <= 0:
        vetoes.append(
            "estimated stop-loss premium is zero: the whole premium would be "
            "at risk, so no premium stop can be defined"
        )
        return result
    target_distance = settings.target_r_multiple * distance
    reward_points = delta_abs * target_distance
    spot_target = spot + target_distance if bullish else spot - target_distance
    gamma = (contract.metrics or {}).get("gamma")
    required_move, move_basis = underlying_move_for_premium_gain(
        reward_points, delta_abs, gamma
    )
    room_points = room_ratio = None
    if assessment is not None:
        room = assessment.room
        room_points, room_ratio = room.room_points, room.room_ratio
        if not room.available or required_move is None:
            waits.append(
                "remaining-room check unavailable "
                f"({room.reason if not room.available else 'no usable Greeks'}); "
                "not eligible until it can be assessed"
            )
            return result
        if not room.open_room:
            atr = assessment.atr or 0.0
            usable = room.room_points - settings.room_buffer_atr * atr
            needed = settings.room_target_fraction * required_move
            if usable < needed:
                vetoes.append(
                    f"insufficient room for the option target: {room.reason}; usable "
                    f"room {usable:.1f} points after a {settings.room_buffer_atr:g} ATR "
                    f"buffer is below {settings.room_target_fraction:g} x the "
                    f"{required_move:.1f}-point underlying move the target needs "
                    f"({move_basis})"
                )
                return result
    risk_costs = estimate_costs(float(ask), premium_at_invalidation, quantity, settings)
    reward_costs = estimate_costs(float(ask), float(ask) + reward_points, quantity, settings)
    gross_risk = risk_points * quantity
    gross_reward = reward_points * quantity
    net_risk = gross_risk + risk_costs
    net_reward = gross_reward - reward_costs

    if net_reward <= 0:
        vetoes.append("estimated net reward is not positive after costs")
        return result
    reward_risk = net_reward / net_risk if net_risk > 0 else 0.0
    if net_risk > settings.max_loss_per_trade:
        vetoes.append(
            f"estimated max loss {net_risk:.0f} exceeds the per-trade limit "
            f"{settings.max_loss_per_trade:g}"
        )
    if reward_risk < settings.min_reward_risk:
        vetoes.append(
            f"estimated reward/risk {reward_risk:.2f} is below the minimum "
            f"{settings.min_reward_risk:g}"
        )
    if vetoes:
        return result

    # ----- duplicate and averaging-down protection.
    key = f"{now.date().isoformat()}:{candidate.candidate_id}:{contract.instrument_key}"
    if state.is_duplicate(key):
        vetoes.append("duplicate signal for this setup and contract")
        return result
    prior_entry = state.active_entry_reference(contract.instrument_key)
    if prior_entry is not None:
        if float(ask) < prior_entry:
            vetoes.append(
                f"averaging down refused: ask {ask:g} is below the active "
                f"entry reference {prior_entry:g} on this contract"
            )
        else:
            vetoes.append("an active signal already exists on this contract")
        return result

    cautions = list(contract.cautions)
    result["plan"] = RiskPlan(
        option_type=option_type,
        instrument_key=contract.instrument_key,
        trading_symbol=contract.trading_symbol,
        expiry=contract.expiry,
        strike=contract.strike,
        lot_size=contract.lot_size,
        lots=lots,
        quantity=quantity,
        entry_reference_ask=float(ask),
        entry_zone_low=float(ask),
        entry_zone_high=float(ask) + settings.slippage_points,
        target_premium=float(ask) + reward_points,
        stop_loss_premium=premium_at_invalidation,
        spot_at_decision=float(spot),
        spot_invalidation=float(invalidation),
        spot_target=float(spot_target),
        exit_logic=exit_logic,
        delta_used=delta_abs,
        premium_at_invalidation_estimate=premium_at_invalidation,
        premium_risk_points_estimate=risk_points,
        premium_reward_points_estimate=reward_points,
        gross_risk_estimate=gross_risk,
        gross_reward_estimate=gross_reward,
        cost_estimate_risk_scenario=risk_costs,
        cost_estimate_reward_scenario=reward_costs,
        net_risk_estimate=net_risk,
        net_reward_estimate=net_reward,
        reward_risk_estimate=reward_risk,
        required_underlying_move=required_move,
        required_move_basis=move_basis,
        room_points=room_points,
        room_ratio=room_ratio,
        assumptions=(
            "ESTIMATE: premium move modelled as |delta| x spot move; gamma and "
            "IV changes ignored in the premium target",
            f"ESTIMATE: target = {settings.target_r_multiple:g}x the spot risk distance",
            f"ESTIMATE: costs = brokerage {settings.brokerage_per_order:g}/order x2, "
            f"fees {settings.fees_percent:g}% of turnover, slippage "
            f"{settings.slippage_points:g} points per side",
            f"ESTIMATE: sized for {lots} lot(s) of {contract.lot_size}",
            "Entry zone starts at the ask; do not chase above the zone high",
        ),
        cautions=tuple(cautions),
    )
    return result
