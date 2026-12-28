"""Replay VX over a recorded 1-minute candle file (research / regression tool).

Runs the PRODUCTION `strategy.vx` module candle by candle exactly as the live loop
would (only candles completed so far are visible), then simulates execution on the
UNDERLYING with the research assumptions:

  entry  = open of the candle after the confirmation candle, +/- 0.5 point slippage
  stop   = VX stop level after the frozen 1-4 ATR clamp (`clamp_stop`)
  target = 2R of the underlying stop distance
  stop-first when a candle touches both, flat at 15:15, costs 0.5 point per trade,
  one position at a time (a signal is blocked while the previous trade is open)

THIS IS A POINT SIMULATION OF THE INDEX. It is not option-premium performance: the
live engine derives the premium stop and 2R target from the contract's delta and the
option bid/ask, none of which exists in historical candles. Never read these numbers
as option P&L.

Usage:  python scripts/vx_replay.py [--fixture PATH] [--date YYYY-MM-DD]
"""
from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import json
import pathlib
import sys
import typing

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from data.candle_builder import Candle  # noqa: E402
from strategy.vx import BULLISH, VXEngine, VXSignal, clamp_stop, detect_signals  # noqa: E402

SLIPPAGE = 0.5
COST = 0.5
TARGET_R = 2.0
FLAT_AT = (15, 15)
DEFAULT_FIXTURE = ROOT / "tests" / "fixtures" / "nifty_2026-12-28_1m.json"
KEY = "NSE_INDEX|Nifty 50"


def load_candles(path: pathlib.Path) -> list[Candle]:
    payload = json.loads(path.read_text())
    return [
        Candle(KEY, "1m", dt.datetime.fromisoformat(s), o, h, l, c, None, True, 1, 1)
        for s, o, h, l, c in payload["candles"]
    ]


def replay_incrementally(candles: typing.Sequence[Candle]) -> list[VXSignal]:
    """Feed the live engine one completed candle at a time (no look-ahead possible)."""
    engine = VXEngine()
    signals: list[VXSignal] = []
    for k in range(1, len(candles) + 1):
        signals.extend(engine.update(candles[:k]))
    return signals


@dataclasses.dataclass
class SimTrade:
    signal: VXSignal
    status: str  # EXECUTED, BLOCKED_LOCK or SKIPPED_CLAMP
    entry_time: dt.datetime | None = None
    entry: float | None = None
    stop: float | None = None
    target: float | None = None
    exit_time: dt.datetime | None = None
    exit_price: float | None = None
    exit_reason: str | None = None
    net_points: float | None = None
    r_multiple: float | None = None
    mfe: float | None = None
    mae: float | None = None


def simulate_underlying(
    signals: typing.Sequence[VXSignal], candles: typing.Sequence[Candle]
) -> list[SimTrade]:
    index = {c.start: i for i, c in enumerate(candles)}
    out: list[SimTrade] = []
    busy_until = -1
    for signal in sorted(signals, key=lambda s: s.signal_time):
        r_idx = index[signal.confirmation.start]
        entry_idx = r_idx + 1
        if r_idx <= busy_until:
            out.append(SimTrade(signal, "BLOCKED_LOCK"))
            continue
        if entry_idx >= len(candles) or candles[entry_idx].start.date() != signal.signal_time.date():
            continue
        sign = 1 if signal.direction == BULLISH else -1
        entry = candles[entry_idx].open + SLIPPAGE * sign
        stop = clamp_stop(entry, signal.stop_level, signal.atr, signal.direction)
        if stop is None:
            out.append(SimTrade(signal, "SKIPPED_CLAMP"))
            continue
        risk = abs(entry - stop)
        target = entry + TARGET_R * risk * sign
        mfe = mae = 0.0
        exit_idx = reason = price = None
        for j in range(entry_idx, len(candles)):
            c = candles[j]
            if c.start.date() != signal.signal_time.date():
                break
            hit_stop = c.low <= stop if sign == 1 else c.high >= stop
            hit_target = c.high >= target if sign == 1 else c.low <= target
            favourable = (c.high - entry) if sign == 1 else (entry - c.low)
            adverse = (entry - c.low) if sign == 1 else (c.high - entry)
            if hit_stop:  # stop first when both are touched in one candle
                exit_idx, reason, price = j, "STOP", stop
                mae = max(mae, risk)
                break
            if hit_target:
                exit_idx, reason, price = j, "TARGET", target
                mfe, mae = max(mfe, favourable), max(mae, adverse)
                break
            mfe, mae = max(mfe, favourable), max(mae, adverse)
            if (c.start.hour, c.start.minute) >= (FLAT_AT[0], FLAT_AT[1] - 1):
                exit_idx, reason, price = j, "EOD", c.close
                break
        if exit_idx is None:
            continue
        net = (price - entry) * sign - COST
        out.append(SimTrade(
            signal, "EXECUTED", candles[entry_idx].start, entry, stop, target,
            candles[exit_idx].start, price, reason, net, net / risk, mfe, mae,
        ))
        busy_until = exit_idx
    return out


def summarize(trades: typing.Sequence[SimTrade]) -> dict[str, typing.Any]:
    done = [t for t in trades if t.status == "EXECUTED"]
    wins = [t for t in done if t.net_points > 0]
    losses = [t for t in done if t.net_points <= 0]
    gross_profit = sum(t.net_points for t in wins)
    gross_loss = -sum(t.net_points for t in losses)
    return {
        "signals_detected": len(trades),
        "blocked_by_lock": sum(1 for t in trades if t.status == "BLOCKED_LOCK"),
        "skipped_by_clamp": sum(1 for t in trades if t.status == "SKIPPED_CLAMP"),
        "executed": len(done),
        "targets": sum(1 for t in done if t.exit_reason == "TARGET"),
        "stops": sum(1 for t in done if t.exit_reason == "STOP"),
        "eod": sum(1 for t in done if t.exit_reason == "EOD"),
        "winners": len(wins), "losers": len(losses),
        "net_points": round(sum(t.net_points for t in done), 1),
        "gross_profit": round(gross_profit, 1), "gross_loss": round(gross_loss, 1),
        "profit_factor": round(gross_profit / gross_loss, 2) if gross_loss else None,
        "avg_r": round(sum(t.r_multiple for t in done) / len(done), 2) if done else None,
    }


def run(fixture: pathlib.Path, day: dt.date) -> tuple[list[SimTrade], dict[str, typing.Any]]:
    candles = load_candles(fixture)
    live = replay_incrementally(candles)
    batch = detect_signals(candles)
    if [s.signal_id for s in live] != [s.signal_id for s in batch]:
        raise SystemExit("incremental (live-style) and batch detection disagree")
    todays = [s for s in live if s.signal_time.date() == day]
    trades = simulate_underlying(todays, candles)
    return trades, summarize(trades)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--fixture", type=pathlib.Path, default=DEFAULT_FIXTURE)
    parser.add_argument("--date", type=dt.date.fromisoformat, default=dt.date(2026, 12, 28))
    args = parser.parse_args(argv)
    trades, summary = run(args.fixture, args.date)
    print(f"VX replay {args.date} (underlying-point simulation, NOT option P&L)")
    for t in trades:
        s = t.signal
        head = f"  {s.signal_time:%H:%M} {s.direction:7} {s.module:8} stop_level {s.stop_level:9.2f} atr {s.atr:6.2f}"
        if t.status == "EXECUTED":
            print(f"{head} -> entry {t.entry_time:%H:%M} @{t.entry:.1f} stop {t.stop:.1f} target {t.target:.1f} "
                  f"exit {t.exit_time:%H:%M} @{t.exit_price:.1f} {t.exit_reason:6} {t.net_points:+.1f} pts ({t.r_multiple:+.2f}R)")
        else:
            print(f"{head} -> {t.status}")
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
