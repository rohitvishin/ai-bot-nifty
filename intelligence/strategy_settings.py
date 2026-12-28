"""Thresholds for the strategy-context layer (structure, room, leg, timeframes).

One flat, validated settings object shared by the pure modules in this
package. Every value is a documented, configurable hypothesis, not a
calibrated optimum: the engine records what it measured for each opportunity
so these can be reviewed against outcomes.
"""
from __future__ import annotations

import typing
from dataclasses import dataclass


@dataclass(frozen=True)
class StrategySettings:
    # --- market structure (levels) -------------------------------------
    swing_neighbors: int = 2  # candles on each side of a fractal swing
    lookback_sessions: int = 3  # sessions of 15m swings considered
    level_cluster_atr: float = 0.5  # levels closer than this x ATR merge into one zone
    min_level_score: float = 2.0  # zone score needed to count as meaningful
    opening_range_minutes: int = 15
    # --- remaining room ------------------------------------------------
    room_min_ratio: float = 1.0  # room / underlying stop distance below this rejects
    room_target_fraction: float = 0.6  # usable room must cover this share of the target move
    room_buffer_atr: float = 0.25  # safety buffer: levels are zones, not walls
    room_full_credit_ratio: float = 3.0  # room ratio that earns the full room score
    # --- leg maturity --------------------------------------------------
    leg_developing_atr: float = 2.0  # leg move (in ATR) where a leg stops being FRESH
    leg_mature_atr: float = 4.0
    leg_exhausted_atr: float = 6.0
    ema_stretch_atr: float = 2.5  # distance from EMA20 (in ATR) counted as stretched
    leg_max_retracement: float = 0.5  # pullback (fraction of the prior swing) kept inside the leg; 0 = plain zigzag
    # --- higher timeframes ---------------------------------------------
    mtf_min_candles: int = 55  # candles needed per timeframe (EMA50 plus margin)
    mtf_max_age_candles: int = 3  # newest candle may be at most this many bars old
    mtf_allow_counter_continuation: bool = False
    # --- breakout / retest quality -------------------------------------
    breakout_weak_body_atr: float = 0.35  # breakout candle body below this x ATR is weak
    breakout_late_seconds: float = 900.0  # time since the breakout candle closed
    breakout_late_extension_atr: float = 1.5  # spot beyond the reference by this x ATR

    def validate(self) -> None:
        if self.swing_neighbors < 1 or self.lookback_sessions < 1:
            raise ValueError("swing_neighbors and lookback_sessions must be at least 1")
        if self.level_cluster_atr <= 0 or self.min_level_score <= 0:
            raise ValueError("level clustering tolerance and minimum score must be positive")
        if self.room_min_ratio < 0 or self.room_buffer_atr < 0:
            raise ValueError("room ratio and buffer must be non-negative")
        if not 0 <= self.room_target_fraction <= 1.5:
            raise ValueError("room_target_fraction must be within [0, 1.5]")
        if self.room_full_credit_ratio <= self.room_min_ratio:
            raise ValueError("room_full_credit_ratio must exceed room_min_ratio")
        if not 0 < self.leg_developing_atr < self.leg_mature_atr < self.leg_exhausted_atr:
            raise ValueError("leg thresholds must be positive and strictly increasing")
        if self.mtf_min_candles < 51:
            raise ValueError("mtf_min_candles must cover EMA50 (at least 51)")
        if self.mtf_max_age_candles < 1:
            raise ValueError("mtf_max_age_candles must be at least 1")


def strategy_settings_from_config(config: typing.Any) -> StrategySettings:
    values = config.strategy
    settings = StrategySettings(
        swing_neighbors=int(values.swing_neighbors),
        lookback_sessions=int(values.lookback_sessions),
        level_cluster_atr=float(values.level_cluster_atr),
        min_level_score=float(values.min_level_score),
        opening_range_minutes=int(values.opening_range_minutes),
        room_min_ratio=float(values.room_min_ratio),
        room_target_fraction=float(values.room_target_fraction),
        room_buffer_atr=float(values.room_buffer_atr),
        room_full_credit_ratio=float(values.room_full_credit_ratio),
        leg_developing_atr=float(values.leg_developing_atr),
        leg_mature_atr=float(values.leg_mature_atr),
        leg_exhausted_atr=float(values.leg_exhausted_atr),
        ema_stretch_atr=float(values.ema_stretch_atr),
        leg_max_retracement=float(values.leg_max_retracement),
        mtf_min_candles=int(values.mtf_min_candles),
        mtf_max_age_candles=int(values.mtf_max_age_candles),
        mtf_allow_counter_continuation=bool(values.mtf_allow_counter_continuation),
        breakout_weak_body_atr=float(values.breakout_weak_body_atr),
        breakout_late_seconds=float(values.breakout_late_seconds),
        breakout_late_extension_atr=float(values.breakout_late_extension_atr),
    )
    settings.validate()
    return settings
