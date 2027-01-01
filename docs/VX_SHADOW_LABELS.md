# VX shadow labels (log-only)

Three research hypotheses are recorded next to every new VX CONTINUE setup in the `vx_shadow_labels`
table (schema v7). They never influence a decision, a risk gate, a disposition or an alert text. Failures
while computing or storing them are logged as `VX_SHADOW failed ...` and swallowed; the VX pipeline continues.

| Label | Column | Definition |
|---|---|---|
| A EMA50 conflict | `ema50_conflict`, `ema50_gap_atr` | `d * (R.close - EMA50) / ATR <= 0`; EMA50 = EMA(alpha 2/51) of the 1m closes, seeded with the first close of the series |
| E bullish far-side weakness | `farside_weak_bull`, `farside_atr` | bullish only: `(R.low - X.midpoint) / ATR < 0.3` (raw value stored for both directions) |
| G expiry day | `expiry_day`, `expiry_day_inferred` | `expiry_day`: trading date equals the active NIFTY expiry (`universe.expiry`). `expiry_day_inferred`: Tuesday (the research proxy), kept for cross-checking |

`R` = confirmation candle, `X` = expansion candle, `d` = +1 bullish / -1 bearish. `history_len` stores how many
candles the EMA50 saw. Fewer than 50 candles: EMA50 fields stay NULL (`INSUFFICIENT_HISTORY`). Fewer than 150:
stored but noted `EMA50_NOT_CONVERGED`.

## What `universe.expiry` is (verified, read-only)

* `main.py` passes `universe.expiry` (the `OptionUniverse` held by `UniverseManager`). It is **the nearest tradable
  expiry found in the Upstox instrument master for the NIFTY index**, chosen by `build_option_universe`
  (`broker/instruments.py`) through `tradable_expiries` / `expiry_is_tradable` (`options/expiry.py`):
  a future expiry, or today's expiry while now < 15:30.
* It is a property of the exchange expiry calendar, not of any selected option contract. Every monitored contract
  is taken from that one expiry, so the contract a VX alert uses has the same expiry, but the value does not depend on
  which strike or side was chosen.
* `UniverseManager.due()` rebuilds the universe when the expiry stops being tradable or a nearer one exists, and it is
  evaluated every loop, so at signal time (VX window ends 14:45) `universe.expiry == trading date` exactly when that
  date is a NIFTY expiry day.
* Holiday-shifted expiries come from the master, not from a weekday rule (`options/expiry.py`: "Nothing here knows weekdays").
  A read-only query of the live master on 2027-01-01 listed 18 NIFTY expiries: 16 Tuesdays and two Mondays
  (2027-01-25, shifted for the Jan 26 holiday, and 2029-12-24). This is why `expiry_day` (real calendar) is stored next
  to `expiry_day_inferred` (Tuesday proxy): they differ on shifted weeks.
* Limits: (1) the master only lists current and future expiries, so it cannot back-validate the replay period; the
  research `G` flag was a Tuesday/prior-session inference. (2) An expiry skipped at build time because its CE or PE side
  is missing is not used; on such a day `expiry_day` would read 0. The build logs this reason. (3) If the process
  cannot rebuild after a failure it keeps the old universe; `due()` logs the rebuild failure.
* If `universe.expiry` is unavailable the label stores NULL with note `EXPIRY_UNKNOWN`.

## Reporting

`scripts/vx_shadow_report.py` (read-only) splits flagged setups into all / alerted / risk-blocked / skipped / other and,
for alerted ones, win / loss / closed-by-time / manual review / still open / alerted-without-opportunity-row. Hit rate
uses completed win/loss outcomes only; missing outcomes are never counted as losses.
