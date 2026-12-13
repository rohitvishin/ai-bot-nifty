"""Data-quality state machine and the actionable-signal data gate.

States (Phase 3 contract):
- HEALTHY: current quote, valid price, no recent gaps, warm-up satisfied.
- STALE: the instrument's latest update is older than the configured
  threshold (or no update age is known at all).
- GAP_DETECTED: missing candle minutes inside the recent window.
- INSUFFICIENT_HISTORY: fewer completed candles than the configured warm-up.
- INVALID: no quote stored or the stored price is unusable.

Precedence is fixed and deterministic: INVALID > STALE > GAP_DETECTED >
INSUFFICIENT_HISTORY > HEALTHY. Any non-HEALTHY state for any required
instrument blocks actionable signals; the gate exists precisely so a high
opportunity score can never override it.
"""

from __future__ import annotations

import enum
import typing
from dataclasses import dataclass


class DataQualityState(enum.Enum):
    HEALTHY = "HEALTHY"
    STALE = "STALE"
    GAP_DETECTED = "GAP_DETECTED"
    INSUFFICIENT_HISTORY = "INSUFFICIENT_HISTORY"
    INVALID = "INVALID"


@dataclass(frozen=True)
class DataQualityResult:
    instrument_key: str
    state: DataQualityState
    reasons: tuple[str, ...]


@dataclass(frozen=True)
class InstrumentInputs:
    quote_present: bool
    ltp_valid: bool
    last_update_age_seconds: float | None
    completed_1m_candles: int
    recent_gap_minutes: int


class DataQualityMonitor:
    def __init__(
        self,
        warmup_minutes: int,
        gap_window_minutes: int,
        stale_after_seconds: float,
    ):
        if warmup_minutes < 0 or gap_window_minutes <= 0 or stale_after_seconds <= 0:
            raise ValueError("data-quality thresholds must be positive")
        self._warmup = warmup_minutes
        self._gap_window = gap_window_minutes
        self._stale_after = stale_after_seconds

    def evaluate(self, instrument_key: str, inputs: InstrumentInputs) -> DataQualityResult:
        reasons: list[str] = []
        if not inputs.quote_present:
            state = DataQualityState.INVALID
            reasons.append("no quote stored for instrument")
        elif not inputs.ltp_valid:
            state = DataQualityState.INVALID
            reasons.append("stored last traded price is missing or unusable")
        elif (
            inputs.last_update_age_seconds is None
            or inputs.last_update_age_seconds > self._stale_after
        ):
            state = DataQualityState.STALE
            reasons.append(
                "latest update is older than "
                f"{self._stale_after:g}s or unknown"
            )
        elif inputs.recent_gap_minutes > 0:
            state = DataQualityState.GAP_DETECTED
            reasons.append(
                f"{inputs.recent_gap_minutes} missing candle minute(s) within "
                f"the last {self._gap_window} minutes"
            )
        elif inputs.completed_1m_candles < self._warmup:
            state = DataQualityState.INSUFFICIENT_HISTORY
            reasons.append(
                f"{inputs.completed_1m_candles} completed 1m candles; warm-up "
                f"requires {self._warmup}"
            )
        else:
            state = DataQualityState.HEALTHY
            reasons.append("current quote, contiguous candles, warm-up met")
        return DataQualityResult(
            instrument_key=instrument_key,
            state=state,
            reasons=tuple(reasons),
        )


def data_gate(
    results: typing.Mapping[str, DataQualityResult],
) -> tuple[bool, dict[str, tuple[str, ...]]]:
    """Return (allowed, blocking reasons per instrument).

    Signals are allowed only when every required instrument evaluates
    HEALTHY. This gate is a hard precondition for actionable signals.
    """
    blocking: dict[str, tuple[str, ...]] = {}
    for key, result in results.items():
        if result.state is not DataQualityState.HEALTHY:
            blocking[key] = (result.state.value,) + result.reasons
    return (not blocking, blocking)
