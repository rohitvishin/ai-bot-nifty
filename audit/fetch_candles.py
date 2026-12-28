import json, sys
from config import load_config
from broker.upstox_client import UpstoxClient
cfg = load_config()
cl = UpstoxClient(cfg.upstox.access_token)
KEY = "NSE_INDEX|Nifty 50"
out = {}
for n in (1, 5, 15):
    rows = cl.get_historical_candles(KEY, n, "2026-12-28", "2026-12-01")
    out[str(n)] = rows
    print(n, len(rows), rows[0][0] if rows else None, rows[-1][0] if rows else None)
json.dump(out, open("audit/candles_raw.json", "w"))
