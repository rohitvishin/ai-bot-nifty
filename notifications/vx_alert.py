"""VX entry alert text (pure; no I/O).

Reuses the existing safety layer of `message_formatter`: every number must be
present and finite, the finished text is scanned for template placeholders and
for any claim that an order was placed, and plain text is produced so symbols
render literally. Outcome messages (target hit / stop-loss hit) continue to use
`message_formatter.format_outcome` through the existing opportunity monitor.
"""
from __future__ import annotations

import dataclasses
import datetime as dt
import typing

from notifications.message_formatter import (
    PlaceholderError,
    _clip,
    _num,
    _text,
    assert_message_safe,
    format_timestamp,
)


@dataclasses.dataclass(frozen=True)
class VXAlertView:
    signal_id: str
    module: str  # CONTINUE or REJECT
    option_type: str  # CE or PE
    signal_time: dt.datetime
    alert_expiry: dt.datetime
    spot: float
    trading_symbol: str
    expiry: dt.date
    strike: float
    option_ltp: float | None
    bid: float | None
    ask: float
    entry_zone_low: float
    entry_zone_high: float
    target_premium: float
    stop_loss_premium: float
    spot_invalidation: float
    est_reward_risk: float
    est_net_risk: float
    quantity: int
    lots: int
    evidence: tuple[str, ...]
    cautions: tuple[str, ...]
    trades_today: int
    max_daily_trades: int
    premium_risk_reward: float = 2.0


def build_vx_alert_view(
    signal_id: str,
    decision: typing.Any,
    vx_signal: typing.Any,
    selection: typing.Any,
    spot: float | None,
    trades_after: int,
    validity_seconds: float,
) -> VXAlertView:
    plan = decision.plan
    if plan is None:
        raise PlaceholderError("decision has no risk plan")
    selected = getattr(selection, "selected", None)
    if selected is None:
        raise PlaceholderError("no selected contract")
    metrics = selected.metrics
    cautions: list[str] = []
    for line in tuple(plan.cautions) + tuple(selected.cautions):
        if line not in cautions:
            cautions.append(line)
    return VXAlertView(
        signal_id=signal_id,
        module=vx_signal.module,
        option_type=plan.option_type,
        signal_time=vx_signal.signal_time,
        alert_expiry=vx_signal.signal_time + dt.timedelta(seconds=validity_seconds),
        spot=spot,  # type: ignore[arg-type]
        trading_symbol=plan.trading_symbol,
        expiry=plan.expiry,
        strike=plan.strike,
        option_ltp=metrics.get("ltp"),
        bid=metrics.get("bid"),
        ask=plan.entry_reference_ask,
        entry_zone_low=plan.entry_zone_low,
        entry_zone_high=plan.entry_zone_high,
        target_premium=plan.target_premium,
        stop_loss_premium=plan.stop_loss_premium,
        spot_invalidation=plan.spot_invalidation,
        est_reward_risk=plan.reward_risk_estimate,
        est_net_risk=plan.net_risk_estimate,
        quantity=plan.quantity,
        lots=plan.lots,
        evidence=tuple(vx_signal.evidence()),
        cautions=tuple(cautions),
        trades_today=trades_after,
        max_daily_trades=decision.max_daily_trades,
    )


def format_vx_alert(view: VXAlertView) -> str:
    """Render the VX entry alert; raises PlaceholderError on any missing value."""
    if view.option_type not in ("CE", "PE"):
        raise PlaceholderError("option type must be CE or PE")
    if view.module not in ("CONTINUE", "REJECT"):
        raise PlaceholderError("VX module must be CONTINUE or REJECT")
    if view.signal_time is None or view.alert_expiry is None:
        raise PlaceholderError("signal time and alert expiry are required")
    if not view.evidence:
        raise PlaceholderError("signal evidence is missing")
    for name, label in (("ask", "entry premium"), ("stop_loss_premium", "stop-loss"), ("target_premium", "target")):
        _num(getattr(view, name), label)          # raises PlaceholderError for missing / non-finite values
    risk_points = float(view.ask) - float(view.stop_loss_premium)
    reward_points = float(view.target_premium) - float(view.ask)
    if risk_points <= 0 or reward_points <= 0:
        raise PlaceholderError("premium stop and target must straddle the entry")
    bid_ask = (
        f"{_num(view.bid, 'bid')} / {_num(view.ask, 'ask')}" if view.bid is not None else "unavailable"
    )
    lines = [
        "NIFTY SIGNAL ENGINE - VX",
        "",
        f"BUY NIFTY {view.option_type}",
        f"Strategy: VX volatility expansion - {view.module}"
        + (" (continuation)" if view.module == "CONTINUE" else " (fade of a rejected expansion)"),
        f"Signal ID: {_text(view.signal_id, 'signal id')}",
        f"Signal time: {format_timestamp(view.signal_time)}",
        "",
        f"NIFTY Spot: {_num(view.spot, 'spot')}",
        f"Contract: {_text(view.trading_symbol, 'contract')}",
        f"Expiry: {view.expiry.isoformat()}  Strike: {_num(view.strike, 'strike', 0)}",
        *([f"Option LTP: {_num(view.option_ltp, 'option LTP')}"] if view.option_ltp else []),
        f"Bid / Ask: {bid_ask}",
        "",
        f"Entry premium (ask): {_num(view.ask, 'entry premium')}",
        f"Entry zone: {_num(view.entry_zone_low, 'entry zone low')} - "
        f"{_num(view.entry_zone_high, 'entry zone high')}",
        f"Target (premium): {_num(view.target_premium, 'target')}",
        f"Stop-Loss (premium): {_num(view.stop_loss_premium, 'stop-loss')}",
        f"Risk/Reward: 1 : {reward_points / risk_points:.1f} on the premium "
        f"(risk {risk_points:.2f}, reward {reward_points:.2f} points)",
        f"Underlying invalidation (NIFTY): {_num(view.spot_invalidation, 'invalidation')}",
        f"Est. risk: Rs {_num(view.est_net_risk, 'risk', 0)} for {view.lots} lot(s) "
        f"({view.quantity} qty); est. reward/risk after assumed costs "
        f"{_num(view.est_reward_risk, 'reward/risk')} (estimates)",
        "",
        "WHY THIS SIGNAL",
        *(f"- {_clip(item)}" for item in view.evidence[:4]),
    ]
    if view.cautions:
        lines += ["", "CAUTIONS", *(f"- {_clip(item)}" for item in view.cautions[:4])]
    lines += [
        "",
        "Risk checks: PASSED",
        f"Daily trade count: {int(view.trades_today)}/{int(view.max_daily_trades)}",
        f"Alert valid until: {view.alert_expiry:%H:%M:%S}",
        "",
        "Manual execution only.",
        "Verify live price and liquidity before placing an order.",
        "This is a signal, not an order or a fill.",
    ]
    return assert_message_safe("\n".join(lines))
