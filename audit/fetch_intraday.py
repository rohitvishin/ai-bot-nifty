import json
from config import load_config
from broker.upstox_client import UpstoxClient
cl = UpstoxClient(load_config().upstox.access_token)
KEY = "NSE_INDEX|Nifty 50"
raw = json.load(open("audit/candles_raw.json"))
for n in (1,5,15):
    try:
        rows = cl.get_intraday_candles(KEY, n)
        print(n, len(rows), rows[0][0] if rows else None, rows[-1][0] if rows else None)
        raw["i"+str(n)] = rows
    except Exception as e:
        print(n, "ERR", e)
json.dump(raw, open("audit/candles_raw.json","w"))
