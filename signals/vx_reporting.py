"""Turn an actionable VX decision into a stored opportunity and a queued alert.

Nothing is recorded unless a valid, placeholder-free alert message can be built,
so a stored opportunity always has a deliverable alert. Recording is atomic in
the store: signal row, ACTIVE opportunity, PENDING Telegram alert, MAE/MFE seed
and the VX setup's `ALERTED` disposition commit together or not at all. The
one-active-opportunity lock, the daily limit and duplicate prevention are
enforced inside that same transaction by the existing store.

Alert-only: this module has no broker access and never creates an order.
"""
from __future__ import annotations

import dataclasses
import logging
import typing

from data.operational_store import (
    OperationalStore,
    OpportunityDraft,
    RecordOutcome,
    signal_id_for,
)
from notifications.message_formatter import PlaceholderError
from notifications.vx_alert import build_vx_alert_view, format_vx_alert
from signals.opportunity_context import build_opportunity_context
from signals.signal_manager import SqliteSignalState

logger = logging.getLogger("nifty-signal-engine.vx")

RECORDED = "RECORDED"
SKIPPED_ACTIVE = "SKIPPED_ACTIVE"
DUPLICATE = "DUPLICATE"
LIMIT_REACHED = "LIMIT_REACHED"
ALERT_BLOCKED = "ALERT_BLOCKED"


@dataclasses.dataclass(frozen=True)
class VXReportResult:
    status: str
    detail: str
    opportunity_id: str | None = None

    @property
    def recorded(self) -> bool:
        return self.status == RECORDED


def report_vx_signal(
    assessment: typing.Any,
    vx_signal: typing.Any,
    selection: typing.Any,
    spot: float | None,
    regime_label: str,
    store: OperationalStore,
    signal_state: SqliteSignalState,
    validity_seconds: float,
) -> VXReportResult:
    decision = assessment.decision
    key = decision.idempotency_key
    signal_id = signal_id_for(key)
    active_id = store.active_opportunity_id()
    if active_id is not None:
        return VXReportResult(
            SKIPPED_ACTIVE,
            f"opportunity {active_id} is still ACTIVE; one opportunity at a time",
            active_id,
        )
    trades_after = signal_state.trades_today(decision.trading_date) + 1
    try:
        text = format_vx_alert(
            build_vx_alert_view(
                signal_id, decision, vx_signal, selection, spot, trades_after, validity_seconds
            )
        )
    except PlaceholderError as exc:
        store.record_data_quality_event(
            decision.decided_at, "ALERT_BLOCKED", "ERROR",
            f"VX alert for {signal_id} failed message validation: {exc}",
        )
        return VXReportResult(ALERT_BLOCKED, f"alert blocked by message validation: {exc}")
    context_values, excursion_seed = build_opportunity_context(
        decision, None, None, selection, spot
    )
    context_values["entry_atr"] = round(float(vx_signal.atr), 4)
    draft = OpportunityDraft(
        market_regime=regime_label or "UNKNOWN",
        score_breakdown={
            "strategy": "VX",
            "module": vx_signal.module,
            "expansion_range_multiple": round(
                vx_signal.expansion.range / vx_signal.mean_prior_range, 3
            ),
            "note": "VX has no opportunity score",
        },
        alert_text=text,
        entry_metrics=None,
        context=context_values,
        excursion_seed=excursion_seed,
        strategy="VX",
        vx_signal_id=vx_signal.signal_id,
    )
    outcome, outcome_id = signal_state.record_signal_outcome(decision, draft)
    if outcome is RecordOutcome.RECORDED:
        return VXReportResult(RECORDED, "recorded ACTIVE; Telegram alert queued", signal_id)
    if outcome is RecordOutcome.ACTIVE_OPPORTUNITY_EXISTS:
        return VXReportResult(
            SKIPPED_ACTIVE,
            f"opportunity {outcome_id} became ACTIVE first; one opportunity at a time",
            outcome_id,
        )
    if outcome is RecordOutcome.DUPLICATE:
        return VXReportResult(DUPLICATE, "duplicate signal (idempotency key already recorded)", outcome_id)
    if outcome is RecordOutcome.LIMIT_REACHED:
        return VXReportResult(LIMIT_REACHED, "daily trade limit reached")
    return VXReportResult(ALERT_BLOCKED, f"unexpected store outcome {outcome!r}")
