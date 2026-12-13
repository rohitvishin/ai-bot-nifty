"""Directional setup engine (Phase 6).

Evaluates breakout-retest and failed-breakout/rejection detectors over the
completed 1m candle series for both directions, attaches the optional
OI-unwinding evidence module when chain-change coverage is reliable, enforces
setup expiry against the exchange clock, and deduplicates candidates by
direction/type/reference. Everything stays in memory; rejected candidates are
never persisted anywhere, and no contract-selection logic lives here.
"""

from __future__ import annotations

import typing

from intelligence.breakout import detect_breakout_retest
from intelligence.failed_breakout import detect_failed_breakout_rejection
from intelligence.oi_unwinding import evaluate_oi_unwinding
from intelligence.setup_schema import (
    DIRECTION_BULLISH,
    SetupCandidate,
    SetupThresholds,
    STATUS_EXPIRED,
    setup_thresholds_from_config,
)

_CHAIN_CE = "CE"
_CHAIN_PE = "PE"


class DirectionalSetupEngine:
    def __init__(self, thresholds: SetupThresholds | None = None):
        self.thresholds = thresholds or SetupThresholds()
        self.thresholds.validate()
        self.last_reasons: list[str] = []

    def evaluate(
        self,
        candles_1m: typing.Sequence[typing.Any],
        chain_metrics: typing.Any | None = None,
        exchange_now: typing.Any = None,
    ) -> list[SetupCandidate]:
        """Return active candidates for both directions; record reasons."""
        reasons: list[str] = []
        candidates: list[SetupCandidate] = []
        for direction in (DIRECTION_BULLISH, "BEARISH"):
            for detector, prefix in (
                (detect_breakout_retest, "breakout"),
                (detect_failed_breakout_rejection, "rejection"),
            ):
                outcome = detector(candles_1m, direction, self.thresholds, prefix)
                if outcome.candidate is not None:
                    candidates.append(
                        self._with_oi_evidence(outcome.candidate, chain_metrics)
                    )
                else:
                    reasons.append(
                        f"{prefix}/{direction.lower()}: {outcome.reasons[-1]}"
                    )

        deduplicated: dict[str, SetupCandidate] = {}
        for candidate in candidates:
            key = (
                f"{candidate.direction}:{candidate.setup_type}:"
                f"{round(candidate.reference_level, 2)}"
            )
            deduplicated[key] = candidate

        now = exchange_now
        active: list[SetupCandidate] = []
        for candidate in deduplicated.values():
            if candidate.is_expired_as_of(now):
                reasons.append(
                    f"candidate {candidate.candidate_id} expired at "
                    f"{candidate.expiry.isoformat()}; excluded from active list"
                )
                continue
            active.append(candidate)
        self.last_reasons = reasons
        return active

    def _with_oi_evidence(
        self, candidate: SetupCandidate, chain_metrics: typing.Any | None
    ) -> SetupCandidate:
        if chain_metrics is None:
            return candidate
        ce_change_total = 0.0
        pe_change_total = 0.0
        ce_count = 0
        pe_count = 0
        for row in getattr(chain_metrics, "strikes", ()):
            change = row.oi_change
            if change is None:
                continue
            if row.option_type == _CHAIN_CE:
                ce_change_total += change
                ce_count += 1
            elif row.option_type == _CHAIN_PE:
                pe_change_total += change
                pe_count += 1
        evidence = evaluate_oi_unwinding(
            direction=candidate.direction,
            ce_oi_change_total=ce_change_total,
            pe_oi_change_total=pe_change_total,
            ce_change_contracts=ce_count,
            pe_change_contracts=pe_count,
            min_oi_contracts=self.thresholds.min_oi_contracts,
        )
        return SetupCandidate(
            **{
                **candidate.__dict__,
                "evidence": candidate.evidence + (evidence.detail,),
                "oi_unwinding_evidence": evidence.detail,
            }
        )
