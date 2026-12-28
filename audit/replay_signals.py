"""Replay the recorded signals through the v2 strategy layer on real Upstox candles.
Diagnostic only. Compares the plain zigzag leg start (old) with the retracement-merged one (new).
Not replayed: option-chain participation, spreads, Greeks (not in historical data)."""
import dataclasses, csv, datetime as dt, functools, json, sys
from types import SimpleNamespace
from zoneinfo import ZoneInfo
from config import load_config
from data.candle_builder import Candle
from data.history import parse_candle_rows, extract_session_closes
from features.technical import build_price_features
from intelligence.directional_engine import DirectionalSetupEngine
from intelligence.mtf_context import HigherTimeframeSeeds
from intelligence.setup_schema import setup_thresholds_from_config
from intelligence.strategy_assessment import assess_candidate, build_market_context
from intelligence.strategy_settings import strategy_settings_from_config
import intelligence.leg_maturity as lm
from signals import entry_metrics as em

TZ = "Asia/Kolkata"; Z = ZoneInfo(TZ); KEY = "NSE_INDEX|Nifty 50"; MIN = dt.timedelta(minutes=1)
CFG = load_config(env={"UPSTOX_ACCESS_TOKEN": "t", "TELEGRAM_BOT_TOKEN": "t", "TELEGRAM_CHAT_ID": "1"})
ST = strategy_settings_from_config(CFG)
ENGINE = DirectionalSetupEngine(setup_thresholds_from_config(CFG))
raw = json.load(open("audit/candles_raw.json"))
FAR = dt.datetime(2027, 1, 1, tzinfo=Z)
def load(n):
    rows = list(raw[str(n)]) + list(raw.get("i%d" % n, []))
    c, _ = parse_candle_rows(rows, KEY, n, TZ, "09:15", "15:30", FAR)
    return c, extract_session_closes(rows, TZ, "15:30")
M1, _ = load(1); M5, CL5 = load(5); M15, _ = load(15)
ORIG = em.find_leg_start

def run(row, mode):
    st = dataclasses.replace(ST, leg_max_retracement=0.0 if mode == "old" else ST.leg_max_retracement)
    now = dt.datetime.fromisoformat(row["signal_timestamp"]).astimezone(Z)
    day = now.date()
    done = [c for c in M1 if c.start.date() == day and c.start + MIN <= now]
    prior5 = [c for c in M5 if c.start.date() < day][-450:]
    prior15 = [c for c in M15 if c.start.date() < day][-150:]
    seeds = HigherTimeframeSeeds()
    seeds.seed("5m", prior5, "replay", {d: v for d, v in CL5.items() if d < day})
    seeds.seed("15m", prior15, "replay")
    price = build_price_features(done)
    atr, ema20 = float(price["atr"].value), float(price["ema20"].value)
    live5 = [c for c in M5 if c.start.date() == day and c.start + 5 * MIN <= now]
    live15 = [c for c in M15 if c.start.date() == day and c.start + 15 * MIN <= now]
    ctx = build_market_context(seeds, live5, live15, done, atr, now, st, "09:15")
    spot = float(done[-1].close)
    want = "BULLISH" if row["direction"] == "BUY_CE" else "BEARISH"
    cands = [c for c in ENGINE.evaluate(done, None, now) if c.direction == want]
    if not cands:
        return None
    ot = "CE" if want == "BULLISH" else "PE"
    return assess_candidate(ot, cands[0], ctx, spot, atr, ema20, done, None, now, dt.time(9, 15), st)

rows = list(csv.DictReader(open("audit/signals_all.csv")))
out = []
for r in rows:
    entry, stop = float(r["entry_reference"]), float(r["stop_loss_price"])
    obs = float(r["observed_premium"])
    R = (obs - entry) / (entry - stop)
    res = {"id": r["opportunity_id"][-6:], "t": r["signal_timestamp"][5:16], "dir": r["direction"][4:],
           "win": r["status"] == "TARGET_HIT", "R": round(R, 2), "v1": float(r["opportunity_score"])}
    for mode in ("old", "new"):
        a = run(r, mode)
        if a is None:
            res[mode] = None; continue
        res[mode] = {
            "leg": a.leg.maturity, "mv": a.leg.leg_move_points, "atr": a.leg.leg_move_atr,
            "room": None if a.room.room_ratio is None else round(a.room.room_ratio, 2),
            "mtf": a.mtf.alignment, "cls": a.mtf.setup_class, "brk": a.breakout.classification,
            "rej": list(a.hard_rejects), "miss": list(a.critical_missing),
        }
    out.append(res)
json.dump(out, open("audit/replay_result.json", "w"), indent=1, default=str)
print("id     time        dir  W   R    | OLD leg(pts/ATR) room mtf  brk  rej | NEW leg(pts/ATR)")
for o in out:
    def f(m):
        if m is None: return "no candidate"
        return f"{m['leg'] or 'NA':10} {m['mv']}/{m['atr']} room={m['room']} {m['mtf']}/{m['cls']} {m['brk']} rej={len(m['rej'])}"
    print(o["id"], o["t"], o["dir"], "W" if o["win"] else "L", f"{o['R']:5}", "|", f(o["old"]), "|", f(o["new"]))
