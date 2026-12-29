"""Replay M1-CONF over recorded 1-minute NIFTY candles (research / regression tool).

Runs the PRODUCTION `strategy.m1_conf` engine exactly as the live loop does: candles are
evaluated in order, the engine pauses after each confirmation, and the cooldown is
started only for a signal that "alerts" (owner decision P3). Here a signal alerts when
the simulated position slot is free; a signal that arrives while a position is open is
SKIPPED_ACTIVE and does not start the cooldown, as in the live loop.

Indicator initialisation (D9): EMA20 and ATR14 start at the first candle of the input
and are carried across sessions; no setup is armed until 5 earlier sessions are in the
input. The live engine loads 14 calendar days of history and applies the same rule, so
a replay should start at least 5 sessions before the first day it reports.

Execution on the UNDERLYING (assumptions inherited from the VX replay tool; the frozen
M1-CONF research simulator was not available):
  entry  = open of the candle after the confirmation candle, +/- 0.5 point slippage
  stop   = the M1-CONF stop as produced by the strategy (already clamped to 1-4 ATR from
           the confirmation close, P6); if the entry is already through it, SKIPPED_STOP
  target = 2R of the entry-to-stop distance
  stop-first when a candle touches both, flat at 15:15, 0.5 point cost per trade,
  one position at a time.

THIS IS A POINT SIMULATION OF THE INDEX, not option-premium performance, and it is
NOT a reproduction of the historical M1-CONF research results (the research source
was unavailable). Never read these numbers as option P&L.

Usage:  python scripts/m1_replay.py --input PATH [--from YYYY-MM-DD] [--to YYYY-MM-DD]
        [--json OUT] [--check-live]
Input:  a JSON list of Upstox candle rows [iso, open, high, low, close, ...] (any order),
        or an object with such a list under "candles".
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
from strategy.m1_conf import (  # noqa: E402
    BULLISH, CANCELLED, CONFIRMED, COOLDOWN_BLOCKED, EXPIRED, ARMED, M1Engine, M1Event, M1Signal,
    M1State,
)

SLIPPAGE = 0.5
COST = 0.5
TARGET_R = 2.0
FLAT_AT = (15, 15)
KEY = "NSE_INDEX|Nifty 50"
SESSION = (dt.time(9, 15), dt.time(15, 30))


def load_candles(path: pathlib.Path) -> list[Candle]:
    payload = json.loads(path.read_text())
    rows = payload["candles"] if isinstance(payload, dict) else payload
    by_start: dict[dt.datetime, Candle] = {}
    for row in rows:
        start = dt.datetime.fromisoformat(str(row[0]))
        o, h, l, c = (float(v) for v in row[1:5])
        if not SESSION[0] <= start.timetz().replace(tzinfo=None) < SESSION[1]:
            continue  # pre-open and post-close prints are not session candles
        by_start[start] = Candle(KEY, "1m", start, o, h, l, c, None, True, 1, 1)
    return [by_start[s] for s in sorted(by_start)]


@dataclasses.dataclass
class SimTrade:
    signal: M1Signal
    status: str  # EXECUTED, SKIPPED_ACTIVE, SKIPPED_STOP or NO_ENTRY
    entry_time: dt.datetime | None = None
    entry: float | None = None
    stop: float | None = None
    target: float | None = None
    exit_time: dt.datetime | None = None
    exit_price: float | None = None
    exit_reason: str | None = None
    net_points: float | None = None
    r_multiple: float | None = None


def simulate(signal: M1Signal, candles: typing.Sequence[Candle], index: dict, busy_until: int) -> tuple[SimTrade, int]:
    c_idx = index[signal.confirmation.start]
    if c_idx <= busy_until:
        return SimTrade(signal, "SKIPPED_ACTIVE"), busy_until
    entry_idx = c_idx + 1
    if entry_idx >= len(candles) or candles[entry_idx].start.date() != signal.signal_time.date():
        return SimTrade(signal, "NO_ENTRY"), busy_until
    sign = 1 if signal.direction == BULLISH else -1
    entry = candles[entry_idx].open + SLIPPAGE * sign
    stop = signal.stop_level
    if (entry - stop) * sign <= 0:
        return SimTrade(signal, "SKIPPED_STOP", entry=entry, stop=stop), busy_until
    risk = abs(entry - stop)
    target = entry + TARGET_R * risk * sign
    for j in range(entry_idx, len(candles)):
        c = candles[j]
        if c.start.date() != signal.signal_time.date():
            break
        if (c.low <= stop) if sign == 1 else (c.high >= stop):
            reason, price = "STOP", stop
        elif (c.high >= target) if sign == 1 else (c.low <= target):
            reason, price = "TARGET", target
        elif (c.start.hour, c.start.minute) >= (FLAT_AT[0], FLAT_AT[1] - 1):
            reason, price = "EOD", c.close
        else:
            continue
        net = (price - entry) * sign - COST
        return SimTrade(signal, "EXECUTED", candles[entry_idx].start, entry, stop, target,
                        c.start, price, reason, net, net / risk), j
    return SimTrade(signal, "NO_ENTRY"), busy_until


def replay(candles: typing.Sequence[Candle], live_style: bool = False) -> tuple[list[M1Event], list[SimTrade]]:
    """Events and simulated trades. `live_style` feeds the engine one candle at a time
    (only candles completed so far are visible) instead of the whole series."""
    engine = M1Engine()
    index = {c.start: i for i, c in enumerate(candles)}
    state, events, trades, busy = M1State(), [], [], -1
    visible = 1 if live_style else len(candles)
    while True:
        produced, state = engine.advance(candles[:visible], state, stop_after_signal=True)
        events.extend(produced)
        for event in produced:
            if event.kind == CONFIRMED:
                trade, busy = simulate(event.signal, candles, index, busy)
                trades.append(trade)
                if trade.status == "EXECUTED":  # the "alert" was recorded: start the cooldown
                    state = state.with_alert(event.setup.direction, event.candle_start)
        if state.last_evaluated is not None and state.last_evaluated >= candles[visible - 1].start:
            if visible == len(candles):
                return events, trades
            visible += 1


def summarize(events, trades, days: set[dt.date]) -> dict[str, typing.Any]:
    ev = [e for e in events if e.candle_start.date() in days]
    tr = [t for t in trades if t.signal.signal_time.date() in days]
    done = [t for t in tr if t.status == "EXECUTED"]
    wins = [t for t in done if t.net_points > 0]
    gross_profit = sum(t.net_points for t in wins)
    gross_loss = -sum(t.net_points for t in done if t.net_points <= 0)
    count = lambda kind: sum(1 for e in ev if e.kind == kind)  # noqa: E731
    return {
        "days": len(days),
        "setups_armed": count(ARMED),
        "cancelled": count(CANCELLED),
        "cancelled_cooldown_blocked": sum(1 for e in ev if e.kind == CANCELLED and e.reason.startswith(COOLDOWN_BLOCKED)),
        "expired": count(EXPIRED),
        "confirmed": count(CONFIRMED),
        "bullish_signals": sum(1 for t in tr if t.signal.direction == BULLISH),
        "bearish_signals": sum(1 for t in tr if t.signal.direction != BULLISH),
        "skipped_active": sum(1 for t in tr if t.status == "SKIPPED_ACTIVE"),
        "skipped_stop": sum(1 for t in tr if t.status == "SKIPPED_STOP"),
        "no_entry": sum(1 for t in tr if t.status == "NO_ENTRY"),
        "executed": len(done),
        "targets": sum(1 for t in done if t.exit_reason == "TARGET"),
        "stops": sum(1 for t in done if t.exit_reason == "STOP"),
        "eod": sum(1 for t in done if t.exit_reason == "EOD"),
        "net_points": round(sum(t.net_points for t in done), 1),
        "profit_factor": round(gross_profit / gross_loss, 2) if gross_loss else None,
        "avg_r": round(sum(t.r_multiple for t in done) / len(done), 2) if done else None,
        "stop_distance_atr": sorted(round(t.signal.stop_distance_atr, 2) for t in tr),
    }


def run(path: pathlib.Path, start: dt.date | None, end: dt.date | None, check_live: bool = False):
    candles = load_candles(path)
    sessions = sorted({c.start.date() for c in candles})
    warm = sessions[:5]
    report_days = {d for d in sessions[5:] if (start is None or d >= start) and (end is None or d <= end)}
    events, trades = replay(candles)
    if check_live:
        live_events, live_trades = replay(candles, live_style=True)
        key = lambda es: [(e.kind, e.setup.setup_id, e.candle_start, e.reason) for e in es]  # noqa: E731
        if key(live_events) != key(events) or [t.status for t in live_trades] != [t.status for t in trades]:
            raise SystemExit("live-style (one candle at a time) and batch replay disagree")
    return candles, sessions, warm, events, trades, summarize(events, trades, report_days)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--input", type=pathlib.Path, required=True)
    parser.add_argument("--from", dest="start", type=dt.date.fromisoformat)
    parser.add_argument("--to", dest="end", type=dt.date.fromisoformat)
    parser.add_argument("--json", type=pathlib.Path)
    parser.add_argument("--check-live", action="store_true")
    args = parser.parse_args(argv)
    candles, sessions, warm, events, trades, summary = run(args.input, args.start, args.end, args.check_live)
    print(f"M1-CONF replay: {len(candles)} candles, {len(sessions)} sessions "
          f"{sessions[0]}..{sessions[-1]}; warm-up only: {', '.join(map(str, warm))}")
    print("UNDERLYING-POINT SIMULATION. Not option P&L. Not a reproduction of the research results.")
    if args.check_live:
        print("live-style (one candle at a time) and batch replay agree")
    for t in trades:
        s = t.signal
        head = (f"  {s.signal_time:%Y-%m-%d %H:%M} {s.direction:7} setup {s.setup.candle.start:%H:%M} "
                f"stop {s.stop_level:9.2f} ({s.stop_distance_atr:.2f} ATR, raw {s.raw_stop:.2f})")
        if t.status == "EXECUTED":
            print(f"{head} -> entry {t.entry:.1f} target {t.target:.1f} exit {t.exit_time:%H:%M} "
                  f"@{t.exit_price:.1f} {t.exit_reason:6} {t.net_points:+.1f} pts ({t.r_multiple:+.2f}R)")
        else:
            print(f"{head} -> {t.status}")
    print(json.dumps(summary, indent=2))
    if args.json:
        args.json.write_text(json.dumps({
            "summary": summary,
            "events": [{"kind": e.kind, "setup_id": e.setup.setup_id, "direction": e.setup.direction,
                        "candle": e.candle_start.isoformat(), "reason": e.reason} for e in events],
            "trades": [{"signal_id": t.signal.signal_id, "status": t.status, "entry": t.entry,
                        "stop": t.stop, "target": t.target, "exit_reason": t.exit_reason,
                        "net_points": t.net_points} for t in trades],
        }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
