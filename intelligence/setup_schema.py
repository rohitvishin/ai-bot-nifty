"""Shared schema and thresholds for directional setup detection (Phase 6).

The setup layer stays strictly separate from option-contract selection: a
candidate describes index price structure and its own trigger/invalidation/
expiry; nothing here references strikes, contracts or execution.
"""

from __future__ import annotations

import typing
from dataclasses import dataclass, field

DIRECTION_BULLISH = "BULLISH"
DIRECTION_BEARISH = "BEARISH"

SETUP_BREAKOUT_RETEST = "BREAKOUT_RETEST"
SETUP_FAILED_BREAKOUT_REJECTION = "FAILED_BREAKOUT_REJECTION"

STATUS_ACTIVE = "ACTIVE"
STATUS_EXPIRED = "EXPIRED"


@dataclass(frozen=True)
class SetupThresholds:
    lookback_candles: int = 20
    breakout_buffer_points: float = 10.0
    retest_tolerance_points: float = 10.0
    max_retest_candles: int = 5
    expiry_minutes: int = 45
    rejection_buffer_points: float = 5.0
    confirm_candles: int = 1
    min_oi_contracts: int = 5

    def validate(self) -> None:
        if self.lookback_candles < 5:
            raise ValueError("lookback_candles must be at least 5")
        if self.breakout_buffer_points <= 0 or self.retest_tolerance_points < 0:
            raise ValueError("breakout buffer must be positive; retest tolerance non-negative")
        if self.max_retest_candles < 1 or self.expiry_minutes < 5:
            raise ValueError("retest window and expiry must be positive and useful")
        if self.rejection_buffer_points <= 0:
            raise ValueError("rejection buffer must be positive")
        if self.confirm_candles < 0 or self.confirm_candles > 3:
            raise ValueError("confirm_candles must be within [0, 3]")
        if self.min_oi_contracts < 1:
            raise ValueError("min_oi_contracts must be at least 1")


def setup_thresholds_from_config(config: typing.Any) -> SetupThresholds:
    """Bridge the typed application config into validated thresholds."""
    setup = config.setup
    return SetupThresholds(
        lookback_candles=int(setup.lookback_candles),
        breakout_buffer_points=float(setup.breakout_buffer_points),
        retest_tolerance_points=float(setup.retest_tolerance_points),
        max_retest_candles=int(setup.max_retest_candles),
        expiry_minutes=int(setup.expiry_minutes),
        rejection_buffer_points=float(setup.rejection_buffer_points),
        confirm_candles=int(setup.confirm_candles),
        min_oi_contracts=int(setup.min_oi_contracts),
    )


@dataclass(frozen=True)
class SetupCandidate:
    """One directional setup candidate (in-memory only; never persisted)."""

    candidate_id: str
    direction: str  # BULLISH or BEARISH
    setup_type: str  # BREAKOUT_RETEST or FAILED_BREAKOUT_REJECTION
    detected_at: typing.Any  # tz-aware exchange datetime of the completing candle
    reference_level: float
    entry_trigger: float
    invalidation_level: float
    exit_logic: str
    evidence: tuple[str, ...] = ()
    expiry: typing.Any = None  # tz-aware exchange datetime
    status: str = STATUS_ACTIVE
    oi_unwinding_evidence: str | None = None
    # Descriptive only (entry-quality instrumentation); never used by any
    # decision. Breakout: start of the breakout candle and the retest extreme
    # (low for bullish, high for bearish). Rejection: start of the rejection
    # candle and its probe extreme beyond the reference.
    breakout_at: typing.Any = None
    retest_price: float | None = None

    def is_expired_as_of(self, exchange_now: typing.Any) -> bool:
        return self.expiry is not None and exchange_now is not None and exchange_now > self.expiry


@dataclass
class DetectionOutcome:
    candidate: SetupCandidate | None = None
    reasons: list[str] = field(default_factory=list)
