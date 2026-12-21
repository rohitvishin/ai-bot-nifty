"""Telegram message formatting (Phase 11) - pure, separate from signal logic.

Guarantees enforced here:
- Every numeric value must be present and finite; a missing value raises
  `PlaceholderError` instead of producing text. Optional facts (bid/ask) are
  rendered as the word "unavailable", never as a blank or a placeholder.
- The finished text is scanned for template placeholders (<...>, {name}),
  null-like tokens and example markers, and for any claim that an order was
  placed, filled or executed. A failing message is never sent.
- Output is plain text (no Markdown/HTML parsing) so symbols such as
  BUY_CE / TRENDING_BULLISH render literally, and stays under Telegram's
  4096-character limit.
- Outcome messages describe SIGNAL outcomes only; they state that nothing is
  a confirmed trade, profit or loss.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import math
import re
import typing

MAX_MESSAGE_CHARS = 4096
_LINE_LIMIT = 150

SETUP_LABELS = {
    "BREAKOUT_RETEST": "Breakout + successful retest",
    "FAILED_BREAKOUT_REJECTION": "Failed breakout / rejection",
}

COMPONENT_LABELS = {
    "market_structure_regime": "Regime",
    "breakout_retest_quality": "Breakout",
    "momentum": "Momentum",
    "leg_maturity": "Leg",
    "remaining_room": "Room",
    "timeframe_alignment": "Timeframes",
    "option_contract_quality": "Option",
    "participation_oi_volume": "Participation",
    "volatility_suitability": "Volatility",
}

_PLACEHOLDER_PATTERNS = (
    re.compile(r"<[^<>\n]{1,80}>"),
    re.compile(r"\{[A-Za-z_][A-Za-z0-9_]*\}"),
    re.compile(r"\b(None|NaN|nan|inf|null|undefined|TODO|TBD|XXX|PLACEHOLDER|placeholder|lorem)\b"),
    re.compile(r"(?i)\bexample (value|symbol|signal|contract)\b"),
)
_FORBIDDEN_CLAIMS = re.compile(
    r"(?i)order\s+(has been\s+|was\s+)?(placed|filled|executed)"
    r"|\b(filled|executed)\s+(at|on)\b|position\s+(opened|entered)"
)


class PlaceholderError(ValueError):
    """A message contained a missing, non-finite or placeholder value."""


def assert_message_safe(text: str) -> str:
    """Raise PlaceholderError unless the message is safe to send live."""
    if not text or not text.strip():
        raise PlaceholderError("message is empty")
    if len(text) > MAX_MESSAGE_CHARS:
        raise PlaceholderError(
            f"message is {len(text)} characters; Telegram allows {MAX_MESSAGE_CHARS}"
        )
    for pattern in _PLACEHOLDER_PATTERNS:
        match = pattern.search(text)
        if match:
            raise PlaceholderError(f"placeholder-like text in message: {match.group(0)!r}")
    claim = _FORBIDDEN_CLAIMS.search(text)
    if claim:
        raise PlaceholderError(f"message claims an order outcome: {claim.group(0)!r}")
    return text


def _num(value: typing.Any, name: str, decimals: int = 2, positive: bool = True) -> str:
    if value is None or isinstance(value, bool):
        raise PlaceholderError(f"{name} is missing")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise PlaceholderError(f"{name} is not numeric") from exc
    if not math.isfinite(number):
        raise PlaceholderError(f"{name} is not finite")
    if positive and number <= 0:
        raise PlaceholderError(f"{name} must be positive")
    return f"{number:,.{decimals}f}"


def _text(value: typing.Any, name: str) -> str:
    if value is None or not str(value).strip():
        raise PlaceholderError(f"{name} is missing")
    return " ".join(str(value).split())


def _clip(text: str, limit: int = _LINE_LIMIT) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 3].rstrip() + "..."


def format_timestamp(moment: dt.datetime) -> str:
    if moment is None or moment.tzinfo is None:
        raise PlaceholderError("timestamp must be timezone-aware")
    return moment.strftime("%Y-%m-%d %H:%M:%S %Z").strip()


# --------------------------------------------------------------------- alert
@dataclasses.dataclass(frozen=True)
class AlertView:
    signal_id: str
    decided_at: dt.datetime
    option_type: str
    regime: str
    setup_type: str
    score: float
    band: str
    coverage_percent: float
    component_summary: tuple[str, ...]
    unavailable_data: tuple[str, ...]
    spot: float
    trading_symbol: str
    expiry: dt.date
    strike: float
    ltp: float
    bid: float | None
    ask: float | None
    entry_zone_low: float
    entry_zone_high: float
    target_premium: float
    stop_loss_premium: float
    spot_invalidation: float
    exit_logic: str
    est_net_risk: float
    est_reward_risk: float
    quantity: int
    lots: int
    evidence: tuple[str, ...]
    cautions: tuple[str, ...]
    trades_today: int
    max_daily_trades: int
    data_confidence: float | None = None
    leg_text: str | None = None
    room_text: str | None = None
    mtf_text: str | None = None
    alert_expiry: dt.datetime | None = None
    entry_ask: float | None = None


def _strategy_texts(assessment: typing.Any) -> tuple[str | None, str | None, str | None]:
    """Compact leg / room / timeframe lines from a StrategyAssessment."""
    if assessment is None:
        return None, None, None
    leg, room, mtf = assessment.leg, assessment.room, assessment.mtf
    leg_text = None
    if leg.available:
        leg_text = (
            f"{leg.maturity} ({leg.leg_move_atr:.1f} ATR, {leg.leg_move_points:.0f} pts"
            + (f", {leg.pace.lower()}" if leg.pace else "") + ")"
        )
    room_text = None
    if room.available:
        if room.open_room:
            room_text = "open (no meaningful level ahead)"
        else:
            room_text = (
                f"{room.room_points:.0f} pts to {room.level_price:,.0f} "
                f"(ratio {room.room_ratio:.1f}x the stop distance)"
            )
    mtf_text = (
        f"5m {mtf.tf5.trend.title()}, 15m {mtf.tf15.trend.title()} "
        f"({mtf.alignment.replace('_', ' ').lower()}, {mtf.setup_class.lower()})"
    )
    return leg_text, room_text, mtf_text


def build_alert_view(
    signal_id: str,
    decision: typing.Any,
    regime_label: str,
    candidate: typing.Any,
    score: typing.Any,
    assessment: typing.Any,
    spot: float | None,
    trades_after: int,
) -> AlertView:
    """Assemble an AlertView from in-memory pipeline artifacts (no IO)."""
    plan = decision.plan
    if plan is None:
        raise PlaceholderError("decision has no risk plan")
    components = []
    for name, component in score.component_scores.items():
        label = COMPONENT_LABELS.get(name, name)
        if component.available:
            components.append(f"{label} {component.earned:.0f}/{component.maximum:.0f}")
        else:
            components.append(f"{label} unavailable")
    unavailable = [COMPONENT_LABELS.get(n, n) for n in score.unavailable_components]
    metrics = assessment.metrics
    for item in assessment.unavailable:
        unavailable.append(
            {"greeks": "Greeks/IV", "open_interest": "open interest",
             "premium_change": "premium movement"}.get(item, item)
        )
    cautions: list[str] = []
    for line in tuple(plan.cautions) + tuple(assessment.cautions):
        if line not in cautions:
            cautions.append(line)
    evidence = list(getattr(candidate, "evidence", ()) or ())
    leg_text, room_text, mtf_text = _strategy_texts(getattr(decision, "assessment", None))
    return AlertView(
        signal_id=signal_id,
        decided_at=decision.decided_at,
        option_type=plan.option_type,
        regime=regime_label,
        setup_type=decision.setup_type or "",
        score=float(score.normalized_score),
        band=str(score.band),
        coverage_percent=float(score.coverage_percent),
        component_summary=tuple(components),
        unavailable_data=tuple(unavailable),
        spot=spot,  # type: ignore[arg-type]
        trading_symbol=plan.trading_symbol,
        expiry=plan.expiry,
        strike=plan.strike,
        ltp=metrics.get("ltp"),  # type: ignore[arg-type]
        bid=metrics.get("bid"),
        ask=metrics.get("ask"),
        entry_zone_low=plan.entry_zone_low,
        entry_zone_high=plan.entry_zone_high,
        target_premium=plan.target_premium,
        stop_loss_premium=plan.stop_loss_premium,
        spot_invalidation=plan.spot_invalidation,
        exit_logic=plan.exit_logic,
        est_net_risk=plan.net_risk_estimate,
        est_reward_risk=plan.reward_risk_estimate,
        quantity=plan.quantity,
        lots=plan.lots,
        evidence=tuple(evidence),
        cautions=tuple(cautions),
        trades_today=trades_after,
        max_daily_trades=decision.max_daily_trades,
        data_confidence=float(score.coverage_percent),
        leg_text=leg_text,
        room_text=room_text,
        mtf_text=mtf_text,
        alert_expiry=getattr(candidate, "expiry", None),
        entry_ask=getattr(plan, "entry_reference_ask", None),
    )


def format_alert(view: AlertView) -> str:
    """Render the entry alert; raises PlaceholderError on any missing value."""
    if view.option_type not in ("CE", "PE"):
        raise PlaceholderError("option type must be CE or PE")
    setup = SETUP_LABELS.get(view.setup_type) or _text(
        view.setup_type.replace("_", " ").capitalize() if view.setup_type else None,
        "setup type",
    )
    if view.bid is not None and view.ask is not None:
        bid_ask = f"{_num(view.bid, 'bid')} / {_num(view.ask, 'ask')}"
    else:
        bid_ask = "unavailable"
    lines = [
        "NIFTY SIGNAL ENGINE",
        "",
        f"BUY NIFTY {view.option_type}",
        f"Signal ID: {_text(view.signal_id, 'signal id')}",
        f"Time: {format_timestamp(view.decided_at)}",
        f"Regime: {_text(view.regime, 'regime')}",
        f"Setup: {setup}",
        f"Signal quality: {_num(view.score, 'score', 0, positive=False)}/100 "
        f"({_text(view.band, 'band')})",
        f"Data confidence: {_num(view.coverage_percent, 'coverage', 0, positive=False)}%",
        "Score parts: " + ", ".join(view.component_summary)
        if view.component_summary else "Score parts: unavailable",
    ]
    if view.leg_text:
        lines.append(f"Leg: {view.leg_text}")
    if view.room_text:
        lines.append(f"Room: {view.room_text}")
    if view.mtf_text:
        lines.append(f"Timeframes: {view.mtf_text}")
    lines += [
        "",
        f"NIFTY Spot: {_num(view.spot, 'spot')}",
        f"Contract: {_text(view.trading_symbol, 'contract')}",
        f"Expiry: {view.expiry.isoformat()}  Strike: {_num(view.strike, 'strike', 0)}",
        f"Option LTP: {_num(view.ltp, 'option LTP')}",
        f"Bid / Ask: {bid_ask}",
        *(
            [f"Entry reference (ask): {_num(view.entry_ask, 'entry reference')}"]
            if view.entry_ask else []
        ),
        "",
        f"Entry zone: {_num(view.entry_zone_low, 'entry zone low')} - "
        f"{_num(view.entry_zone_high, 'entry zone high')}",
        f"Target (premium): {_num(view.target_premium, 'target')}",
        f"Stop-Loss (premium): {_num(view.stop_loss_premium, 'stop-loss')}",
        f"Invalidation (NIFTY): {_num(view.spot_invalidation, 'invalidation')}",
        f"Exit logic: {_clip(_text(view.exit_logic, 'exit logic'))}",
        f"Est. risk: Rs {_num(view.est_net_risk, 'risk', 0)} for {view.lots} lot(s) "
        f"({view.quantity} qty); est. reward/risk "
        f"{_num(view.est_reward_risk, 'reward/risk')} (estimates, after assumed costs)",
        "",
        "WHY THIS SIGNAL",
    ]
    if not view.evidence:
        raise PlaceholderError("signal evidence is missing")
    lines.extend(f"- {_clip(item)}" for item in view.evidence[:4])
    if view.unavailable_data:
        lines.append("Unavailable data: " + ", ".join(view.unavailable_data))
    if view.cautions:
        lines.append("")
        lines.append("CAUTIONS")
        lines.extend(f"- {_clip(item)}" for item in view.cautions[:4])
    lines += [
        "",
        "Risk checks: PASSED",
        f"Daily trade count: {int(view.trades_today)}/{int(view.max_daily_trades)}",
        "",
        *(
            [f"Alert valid until: {view.alert_expiry:%H:%M} (setup expiry)"]
            if view.alert_expiry is not None else []
        ),
        "Manual execution only.",
        "Verify live price and liquidity before placing an order.",
        "This is a signal, not an order or a fill.",
    ]
    return assert_message_safe("\n".join(lines))


# ------------------------------------------------------------------- outcome
@dataclasses.dataclass(frozen=True)
class OutcomeView:
    opportunity_id: str
    status: str  # TARGET_HIT or STOP_LOSS_HIT
    trading_symbol: str
    entry_reference: float
    level: float  # target price or stop-loss price
    observed_premium: float | None
    outcome_at: dt.datetime
    price_basis: str = "LTP"  # BID, LTP, LTP_FALLBACK or UNAVAILABLE
    exit_reason: str | None = None
    rule_detail: str | None = None  # text of an underlying exit rule that fired


_UNDERLYING_EXITS = {
    "UNDERLYING_INVALIDATION": "Underlying invalidation level traded",
    "UNDERLYING_CANDLE_CLOSE": "Completed 1m candle closed back through the broken level",
}


def format_outcome(view: OutcomeView) -> str:
    if view.status == "TARGET_HIT":
        title, level_label, ending = "TARGET HIT", "Target", "profit"
    elif view.status == "STOP_LOSS_HIT":
        title, level_label, ending = "STOP-LOSS HIT", "Stop-Loss", "loss"
    else:
        raise PlaceholderError(f"no outcome message for status {view.status!r}")
    if view.exit_reason in _UNDERLYING_EXITS:
        level_line = (
            f"Exit rule: {_UNDERLYING_EXITS[view.exit_reason]}"
            + (f" ({_clip(view.rule_detail)})" if view.rule_detail else "")
        )
    else:
        level_line = f"{level_label}: {_num(view.level, level_label.lower())}"
    if view.observed_premium is None:
        if view.exit_reason not in _UNDERLYING_EXITS:
            raise PlaceholderError("observed premium is missing")
        premium_line = "Observed Premium: unavailable (no fresh option quote at the exit)"
    else:
        basis_label = {"BID": "BID", "LTP_FALLBACK": "LTP, no bid available"}.get(
            view.price_basis, "LTP"
        )
        premium_line = (
            f"Observed Premium: {_num(view.observed_premium, 'observed premium')} "
            f"({basis_label})"
        )
    lines = [
        "NIFTY OPPORTUNITY UPDATE",
        "",
        f"Status: {title}",
        f"Opportunity ID: {_text(view.opportunity_id, 'opportunity id')}",
        f"Contract: {_text(view.trading_symbol, 'contract')}",
        "",
        f"Entry Reference: {_num(view.entry_reference, 'entry reference')}",
        level_line,
        premium_line,
        "",
        f"Time: {format_timestamp(view.outcome_at)}",
        "",
        f"Signal outcome: {title}",
        f"Manual execution only. This is not a confirmed trade or {ending}.",
    ]
    return assert_message_safe("\n".join(lines))
