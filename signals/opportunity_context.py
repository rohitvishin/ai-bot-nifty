"""Assemble the strategy context persisted with each reported opportunity.

Pure function: it flattens the StrategyAssessment, the risk plan, the score and
the selected contract's quote facts into the columns of `opportunity_context`.
Only values that were actually measured are stored; everything else stays None
(a value that could not be measured is never estimated).
"""
from __future__ import annotations

import json
import typing


def _round(value: typing.Any, digits: int = 4) -> typing.Any:
    return round(float(value), digits) if isinstance(value, (int, float)) else value


def build_opportunity_context(
    decision: typing.Any,
    candidate: typing.Any,
    score: typing.Any,
    selection: typing.Any,
    spot: float | None,
) -> tuple[dict[str, typing.Any], dict[str, typing.Any]]:
    """Return (context columns, excursion baseline) for `OpportunityDraft`."""
    plan = decision.plan
    assessment = getattr(decision, "assessment", None)
    metrics = {}
    selected = getattr(selection, "selected", None)
    if selected is not None:
        metrics = dict(getattr(selected, "metrics", None) or {})

    context: dict[str, typing.Any] = {
        "scoring_version": getattr(score, "scoring_version", None),
        "signal_quality": _round(getattr(score, "normalized_score", None)),
        "data_confidence": _round(getattr(score, "coverage_percent", None)),
        "entry_spot": _round(spot, 2),
        "exit_invalidation_level": _round(plan.spot_invalidation, 2),
        "exit_reference_level": _round(getattr(candidate, "reference_level", None), 2),
        "breakout_at": (
            candidate.breakout_at.isoformat()
            if getattr(candidate, "breakout_at", None) is not None else None
        ),
        "required_underlying_move": _round(getattr(plan, "required_underlying_move", None)),
        "required_move_basis": getattr(plan, "required_move_basis", None),
        "days_to_expiry": metrics.get("days_to_expiry"),
        "option_bid": metrics.get("bid"),
        "option_ask": metrics.get("ask"),
        "option_spread_percent": _round(metrics.get("spread_percent")),
        "option_quote_age_seconds": _round(metrics.get("quote_age_seconds"), 2),
        "option_bid_qty": metrics.get("bid_qty"),
        "option_ask_qty": metrics.get("ask_qty"),
        "option_volume": metrics.get("volume_today"),
        "option_oi": metrics.get("oi"),
        "option_delta": metrics.get("delta"),
        "option_gamma": metrics.get("gamma"),
        "option_iv": metrics.get("iv"),
    }
    diagnostics: dict[str, typing.Any] = {}
    if assessment is not None:
        context["entry_atr"] = _round(assessment.atr)
        context.update(assessment.persistence_fields())
        diagnostics = {
            "leg": {
                "reason": assessment.leg.reason,
                "exhaustion_signs": list(assessment.leg.exhaustion_signs),
                "start": (
                    assessment.leg.leg_start_time.isoformat()
                    if assessment.leg.leg_start_time else None
                ),
                "move_points": assessment.leg.leg_move_points,
                "move_atr": assessment.leg.leg_move_atr,
                "ema20_distance_atr": assessment.leg.ema20_distance_atr,
                "source": assessment.leg.leg_source,
            },
            "room": assessment.room.reason,
            "mtf": assessment.mtf.reason,
            "breakout": list(assessment.breakout.evidence),
        }
    if score is not None:
        diagnostics["unavailable"] = list(getattr(score, "unavailable_components", ()))
    blob = json.dumps(diagnostics, sort_keys=True, separators=(",", ":"), default=str)
    context["diagnostics_json"] = blob if len(blob) <= 4000 else None
    excursion_seed = {
        "entry_underlying": _round(spot, 2),
        "entry_premium": _round(plan.entry_reference_ask, 2),
    }
    return context, excursion_seed
