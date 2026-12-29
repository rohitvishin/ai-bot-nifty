"""Turn an actionable M1-CONF decision into a stored opportunity and a queued alert.

Nothing is recorded unless a valid, placeholder-free alert message can be built,
so a stored opportunity always has a deliverable alert. Recording is atomic in
the store: signal row, ACTIVE opportunity, PENDING Telegram alert, MAE/MFE seed
the M1-CONF setup's `ALERTED` status and its direction's cooldown (owner decision
P3) commit together or not at all. The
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
from notifications.m1_alert import build_m1_alert_view, format_m1_alert
from signals.opportunity_context import build_opportunity_context
from signals.signal_manager import SqliteSignalState
from strategy.m1_conf import STRATEGY_NAME

logger = logging.getLogger("nifty-signal-engine.m1")

RECORDED = "RECORDED"
SKIPPED_ACTIVE = "SKIPPED_ACTIVE"
DUPLICATE = "DUPLICATE"
LIMIT_REACHED = "LIMIT_REACHED"
ALERT_BLOCKED = "ALERT_BLOCKED"


@dataclasses.dataclass(frozen=True)
class M1ReportResult:
    status: str
    detail: str
    opportunity_id: str | None = None

    @property
    def recorded(self) -> bool:
        return self.status == RECORDED


def report_m1_signal(
    assessment: typing.Any,
    m1_signal: typing.Any,
    selection: typing.Any,
    spot: float | None,
    regime_label: str,
    store: OperationalStore,
    signal_state: SqliteSignalState,
    validity_seconds: float,
) -> M1ReportResult:
    decision = assessment.decision
    key = decision.idempotency_key
    signal_id = signal_id_for(key)
    active_id = store.active_opportunity_id()
    if active_id is not None:
        return M1ReportResult(
            SKIPPED_ACTIVE,
            f"opportunity {active_id} is still ACTIVE; one opportunity at a time",
            active_id,
        )
    trades_after = signal_state.trades_today(decision.trading_date) + 1
    try:
        text = format_m1_alert(
            build_m1_alert_view(
                signal_id, decision, m1_signal, selection, spot, trades_after, validity_seconds
            )
        )
    except PlaceholderError as exc:
        store.record_data_quality_event(
            decision.decided_at, "ALERT_BLOCKED", "ERROR",
            f"M1-CONF alert for {signal_id} failed message validation: {exc}",
        )
        return M1ReportResult(ALERT_BLOCKED, f"alert blocked by message validation: {exc}")
    context_values, excursion_seed = build_opportunity_context(
        decision, None, None, selection, spot
    )
    context_values["entry_atr"] = round(float(m1_signal.atr), 4)
    draft = OpportunityDraft(
        market_regime=regime_label or "UNKNOWN",
        score_breakdown={
            "strategy": STRATEGY_NAME,
            "setup_id": m1_signal.setup.setup_id,
            "stop_distance_atr": round(m1_signal.stop_distance_atr, 3),
            "note": "M1-CONF has no opportunity score",
        },
        alert_text=text,
        entry_metrics=None,
        context=context_values,
        excursion_seed=excursion_seed,
        strategy=STRATEGY_NAME,
        m1_setup_id=m1_signal.setup.setup_id,
    )
    outcome, outcome_id = signal_state.record_signal_outcome(decision, draft)
    if outcome is RecordOutcome.RECORDED:
        return M1ReportResult(RECORDED, "recorded ACTIVE; Telegram alert queued", signal_id)
    if outcome is RecordOutcome.ACTIVE_OPPORTUNITY_EXISTS:
        return M1ReportResult(
            SKIPPED_ACTIVE,
            f"opportunity {outcome_id} became ACTIVE first; one opportunity at a time",
            outcome_id,
        )
    if outcome is RecordOutcome.DUPLICATE:
        return M1ReportResult(DUPLICATE, "duplicate signal (idempotency key already recorded)", outcome_id)
    if outcome is RecordOutcome.LIMIT_REACHED:
        return M1ReportResult(LIMIT_REACHED, "daily trade limit reached")
    return M1ReportResult(ALERT_BLOCKED, f"unexpected store outcome {outcome!r}")
