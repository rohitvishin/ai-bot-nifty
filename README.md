# NIFTY Options Signal Engine - M1-CONF strategy
Python NIFTY 50 intraday CE/PE opportunity detector with Telegram alerts. Upstox
market data. **Alert-only: the engine never places, modifies or closes a broker
order; every trade is executed manually by you.**

**Active strategy on this branch (`M1-CONF`): M1-CONF** (one-minute stretch reversal
with two-close confirmation, `strategy/m1_conf.py`). It is the only strategy that
generates signals. There is no strategy switch. VX and the earlier breakout/retest,
scoring and multi-timeframe modules remain in the repository as unused history, but the
live loop does not import or execute them (a test checks this in a clean interpreter).
`opportunities.strategy` is `M1-CONF` for new rows.

### Source and known limitations
- The frozen research implementation (`/tmp/research/early/models.py`) was **not
  available**, so its checksum could not be verified. The rules below implement the
  written M1-CONF specification plus owner-approved decisions (D1-D12, P1-P6 in
  `docs/M1_CONF_IMPLEMENTATION_PLAN.md`). **Exact reproduction of the historical research
  results is not claimed.**
- **Docstring discrepancy:** the research docstring says "no setup bar in the prior 5
  bars", but the research code checked only the previous bar, and the historical results
  came from the code. This implementation follows the code: previous bar only.

## M1-CONF rules (`strategy/m1_conf.py`, constants in `M1Settings`, not configurable)
Completed 1-minute NIFTY candles only. Bearish is the exact mirror of bullish.
1. **Indicators**: EMA20 of closes (seeded with the first close, carried across sessions,
   never reset) and Wilder ATR14 (first candle seeds with its range; true range uses the
   previous close, also across days). **Warm-up (D9):** no setup is armed until the
   series contains at least 5 earlier sessions; the engine loads 14 calendar days of
   1-minute history at startup and replay applies the same rule.
2. **Bullish setup candle** (all inclusive `>=`, EMA20 and ATR at the setup candle):
   `(EMA20 - close) / ATR >= 2.0`; lower wick `>= 50%` of the range; close in the top 40%
   of the range; range `>= 0.8 ATR`; at least 25 completed regular-session candles
   before it; the previous candle is not itself a bullish setup candle.
3. **One armed setup per direction**; later same-direction setups are ignored until it
   resolves. Directions are independent.
4. **On each later candle**, in this order: **cancel** if it closes below the setup low;
   **confirm** on setup+2..setup+5 (inclusive) if it and the previous candle both close
   above the setup high (never on setup+1; the first qualifying candle wins; a valid
   confirmation on setup+5 is accepted, not expired); **expire** at setup+5 otherwise.
   An armed setup also expires when the session ends.
5. **Stop**: `min(low[setup..confirmation]) - 0.25 x ATR(confirmation)`, with its distance
   from the confirmation close clamped to 1-4 ATR (widened below 1 ATR, pulled in above
   4 ATR; never skipped).
6. **Cooldown**: after an **alerted** signal (passed contract validation and risk checks,
   alert recorded), the next 10 completed candles cannot produce a same-direction signal
   (the signal candle is not counted). Rejected or blocked signals do not consume it. A
   confirmation inside the cooldown ends the setup as `CANCELLED` with reason
   `COOLDOWN_BLOCKED`. The cooldown is stored in SQLite and survives restarts.
7. Signal time is the close of the confirmation candle. Bullish -> BUY CE, bearish -> BUY PE.

### Option premium plan (never index points translated into premium)
`stop premium = ask - |delta| x (spot - M1-CONF stop)`, `target premium = ask + 2 x (ask - stop premium)`:
a 2R target on the PREMIUM risk, from the contract's feed delta. If the ask, a reliable delta or a
positive stop premium is unavailable, or the spot has already reached the stop, the alert is
**blocked** and the reason is stored. Contract validation (spread, depth, volume/OI, quote freshness,
expiry) is the existing infrastructure; the old "falling premium contradicts the setup" filter stays off
(it is not an M1-CONF rule).

### Risk controls kept from the existing engine (unchanged thresholds)
Data-quality gate, segment open, trading hours and `RISK_LAST_ENTRY_TIME`, `MAX_DAILY_TRADES`
(default 2), expiry tradable, spot-drift "do not chase", cost-adjusted `RISK_MIN_REWARD_RISK`,
`RISK_MAX_LOSS_PER_TRADE`, duplicate and averaging-down protection, and the **one-active-opportunity
lock** (checked inside the recording transaction). A signal is valid for `M1_SIGNAL_VALIDITY_SECONDS`
(default 120) after its confirmation candle.

### Lifecycle, persistence and restart
Every setup is a row in `m1_setups` (schema v7) with its setup and confirmation OHLC, EMA20, ATR,
raw and clamped stop and signal time. Status: `ARMED` (waiting; a confirmed signal stays `ARMED`
with its confirmation columns filled until the alert decision), `CANCELLED`, `EXPIRED`, `ALERTED`,
`VALIDATION_REJECTED`, `RISK_BLOCKED` or `SKIPPED_ACTIVE`. `ALERTED`, the opportunity, the Telegram
alert and the direction's cooldown (`m1_cooldowns`) are written in one transaction. `m1_engine_state`
holds the last evaluated candle. On restart the armed setups, cooldowns and undecided signals are
restored and missed candles are evaluated in order, so no setup is lost, no window is reset or
extended and no alert is repeated. Today's candles must be gap-free from the open and the startup
minute must come from the exchange (the first feed-built candle is partial) before anything is
evaluated; until then the engine re-fetches the intraday candles and waits.
```
python main.py --store-status          # includes m1_funnel_today / m1_funnel_all
```

### Historical replay (underlying points only, never option P&L)
```
python scripts/m1_replay.py --input tests/fixtures/nifty_1m_2026-12-18_2026-12-29.json --check-live
```
Runs the production engine candle by candle (`--check-live` also verifies one-candle-at-a-time and
batch evaluation agree). Execution assumptions are inherited from the VX replay tool because the
M1-CONF research simulator was not available. The results pin this implementation; they are not
the research results. See `docs/M1_CONF_IMPLEMENTATION_PLAN.md`.

## Option expiry and universe refresh

The active expiry is the nearest **tradable** expiry in the current Upstox instrument
master: a future date, or today's date only until the session close (`MARKET_CLOSE`).
Dates and weekdays are never hardcoded, so holiday-shifted and irregular expiries just
follow the master. The chosen expiry must offer both CE and PE contracts (otherwise it
is skipped and the reason logged); rows with a wrong segment, missing key, bad lot size,
strike or date are dropped.

`broker/universe_manager.py` re-reads the master and rebuilds the universe whenever the
active expiry stops being the nearest tradable one (for example at the expiring
session's close). The collector then unsubscribes the old contracts and subscribes the
new ones on the live feed (`MarketDataCollector.update_instrument_keys`); contracts of an
ACTIVE opportunity stay subscribed. If a rebuild fails the old universe is kept but
reported untradable: option selection is suspended (log `Option selection SUSPENDED`),
the risk layer vetoes any signal on an expired expiry, and the rebuild is retried every
60 seconds.

Logs to watch: `Expiry selection at startup`, `Expiry status` (date, active expiry,
universe expiry, available expiries), `Option universe rebuilt`, `Subscriptions updated
after universe rebuild`, `Selection ATM ... expiry=`, and `expiry=` / `contract=` in
`Candidate review`.

## Non-negotiable rules (summary)

- Decision-support and alerting only; never places, modifies or cancels orders.
- No market-data archive, no backtesting dataset, no ML, no dashboard.
- Market data stays in memory; SQLite holds operational state only.
- Hard safety/data-quality gates are separate from and outrank the opportunity score.
- Missing Upstox data stays explicitly unavailable; nothing is fabricated.

## Repository layout

```text
main.py                  entry point; startup/shutdown flow
config.py                typed configuration loading and validation
requirements.txt         bounded dependencies
.env.example             configuration placeholders (never real secrets)
broker/                  Upstox API/WebSocket/instrument wrappers (Phase 1+)
data/                    collector, normalizer, candles, data quality, store
features/                technical/volatility/option-chain features
intelligence/            regime, setups, directional engine, scoring
options/                 contract selection and evaluation
risk/                    risk gates and final decision
signals/                 signal lifecycle management
notifications/           Telegram delivery
tests/                   pytest suite with synthetic fixtures only
scripts/                 operational CLI helpers (e.g. data health)
logs/                    runtime logs (gitignored)
```

## Run with Docker (recommended)

Requires Docker Desktop (or Docker Engine + Compose v2). The image uses
Python 3.12, runs as an unprivileged user on a read-only filesystem, and
contains no secrets and no order-placement code.

```bash
cd nifty-signal-engine
cp .env.example .env          # first time only; fill in the three secrets
docker compose up -d --build  # build and start in the background
docker compose logs -f        # follow the live log (Ctrl-C leaves it running)
docker compose ps             # STATUS shows "healthy" after ~20 seconds
docker compose down           # stop and remove the container (data is kept)
```

Useful one-off commands (run beside the live container, same volume):

```bash
docker compose run --rm engine python main.py --check-config
docker compose run --rm engine python main.py --discover
docker compose exec engine python main.py --store-status
docker compose exec engine python scripts/data_health.py --duration 20
docker compose run --rm --no-deps --entrypoint python engine -m pytest -o addopts= -p no:cacheprovider -q
```

How it works:

- Secrets come from `.env` via `env_file` at start-up only; `.dockerignore`
  keeps `.env`, local databases and logs out of the image.
- Everything the engine writes lives on the named volume `engine-data`
  mounted at `/data`: the SQLite operational store
  (`/data/operational.sqlite3`), rotating logs (`/data/logs`) and the
  liveness heartbeat. Signals, the daily trade counter, active opportunities
  and pending Telegram messages therefore survive `docker compose down`,
  restarts and rebuilds. `docker compose down -v` deletes that volume.
  The container does NOT use the `operational.sqlite3` in your project
  folder; it starts with its own empty store.
- `restart: unless-stopped` brings the engine back after crashes or a reboot.
  `docker stop` sends SIGTERM and the engine shuts down gracefully (usually
  within seconds; limit 40s).
- Health: the main loop refreshes a heartbeat file every 5 seconds and
  Docker marks the container `unhealthy` if it goes stale (90s).
- Container logs are capped at 5 x 10 MB. Application logs also rotate under
  `/data/logs`.

Operating notes:

- Use an Upstox **Analytics access token** for `UPSTOX_ACCESS_TOKEN`. It is
  read-only, valid for one year, and covers everything this engine uses
  (Market Data and real-time streaming); it cannot place, modify or cancel
  orders, which backs up the project rule that orders are never placed.
  Normal Upstox access tokens expire daily and are not recommended here.
  The engine does not warn before expiry, so note the token's expiry date
  (decode the `exp` claim or check the Upstox developer dashboard) and renew
  it in time.
- After changing `UPSTOX_ACCESS_TOKEN` in `.env`, apply it with
  `docker compose up -d --force-recreate` (changes to `.env` are only read
  when the container is created). With an expired token the engine logs a
  clear error and exits with code 3; Docker keeps retrying with growing
  delays until the token is renewed.
- Upstox IP rules apply to the machine's public IP; the container uses the
  Docker host's IP, so whitelist that one (on a VPS, its static IP).
- Set `TELEGRAM_SEND_ENABLED=false` in `.env` for a dry run that stores
  alerts without sending them.

## Install on a VPS with Docker

Needs Docker Engine with Compose v2 on the VPS. The engine opens no ports,
so it does not conflict with other containers, and no domain or reverse
proxy is needed.

1. **Copy the project** (from your computer). It is not a git repo, so use
   rsync; this skips the local venv, database and logs:

   ```bash
   rsync -av --exclude .venv --exclude data --exclude logs \
     --exclude __pycache__ --exclude .pytest_cache \
     nifty-signal-engine/ user@VPS_IP:~/nifty-signal-engine/
   ```

   If you do not copy `.env`, create it on the VPS with
   `cp .env.example .env` and fill in the three secrets.

2. **Protect secrets and check the clock** (on the VPS):

   ```bash
   cd ~/nifty-signal-engine
   chmod 600 .env
   timedatectl          # "System clock synchronized: yes"
                        # otherwise: sudo timedatectl set-ntp true
   ```

3. **Whitelist the VPS public IP** in the Upstox app settings if Upstox
   calls fail with auth/IP errors.

4. **Build and validate** (build on the VPS; an image built on an Apple
   Silicon Mac is arm64 and will not run on an x86 VPS):

   ```bash
   docker compose build
   docker compose run --rm engine python main.py --check-config
   ```

5. **Dry run first (recommended).** Set `TELEGRAM_SEND_ENABLED=false` in
   `.env`, then:

   ```bash
   docker compose up -d
   docker compose ps                                   # "healthy" after ~20s
   docker compose logs -f --tail 100
   docker compose exec engine python main.py --store-status
   ```

   After one market session, set `TELEGRAM_SEND_ENABLED=true` and apply it
   with `docker compose up -d --force-recreate`.

6. **Run for real.** Start the engine before 09:15 IST: candle warm-up takes
   about 60 minutes and is lost on every restart. Containers restart
   automatically after a crash or VPS reboot (`restart: unless-stopped`).

Updating after code changes: rsync again, then `docker compose up -d --build`.
Stopping: `docker compose stop` (sends the Telegram stop notice) or
`docker compose down` (data volume is kept).

Before relying on it, note the token expiry date (no warning is sent) and
keep an eye on disk space; automatic disk monitoring is not implemented yet.

## Setup without Docker (Python 3.12+)

```bash
cd nifty-signal-engine
python3.12 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env   # then fill in real Upstox/Telegram credentials
```

## Verify installation

```bash
# Configuration validation only; prints a readable failure if required
# variables are missing or invalid. Secrets are never displayed.
python main.py --check-config

# Upstox auth check plus NIFTY instrument-mapping/universe summary.
python main.py --discover

# Operational store health: schema version, tables, counters, retention.
python main.py --store-status

# Live feed health report (connection, subscriptions, staleness, counters).
python scripts/data_health.py --duration 20

# Test suite (synthetic fixtures only; no live credentials needed).
pytest
```

## Running

```bash
python main.py
```

Phase 0 runs a validated skeleton loop only. Later phases replace it with
the live pipeline: feed -> candles -> features -> regime -> setups ->
scoring -> contract selection -> risk gates -> signal -> Telegram.

## Configuration variables

| Variable | Required | Default | Purpose |
|---|---|---|---|
| UPSTOX_ACCESS_TOKEN | yes | - | Upstox API access token (secret) |
| TELEGRAM_BOT_TOKEN | yes | - | Telegram bot token (secret) |
| TELEGRAM_CHAT_ID | yes | - | Alert recipient chat ID (secret) |
| TIMEZONE | no | Asia/Kolkata | IANA timezone for time handling |
| MARKET_OPEN | no | 09:15 | Exchange open (HH:MM) |
| MARKET_CLOSE | no | 15:30 | Exchange close (HH:MM) |
| MAX_DAILY_TRADES | no | 2 | Max actionable signals per day |
| M1_SIGNAL_VALIDITY_SECONDS | no | 120 | How long after its confirmation candle an M1-CONF signal may still raise an alert (30-600). A leftover `VX_SIGNAL_VALIDITY_SECONDS` is ignored |
| ALERT_SCORE_THRESHOLD | no | 75 | UNUSED since the VX conversion (VX has no score); safe to leave in `.env` |
| OPERATIONAL_DB_PATH | no | operational.sqlite3 | SQLite operational store path |
| LOG_LEVEL | no | INFO | Application log level |
| LOG_DIR | no | logs | Log directory |
| DIAGNOSTIC_MESSAGES_ENABLED | no | false | Diagnostic Telegram messages (dev only) |
| NIFTY_INDEX_NAME | no | NIFTY 50 | Index resolved via instrument search |
| MONITOR_STRIKE_SPAN | no | 15 | Strikes each side of ATM monitored |
| FEED_MODE | no | full | Feed subscription mode (ltpc/full) |
| STALE_FEED_SECONDS | no | 15 | Stale threshold per instrument |
| FEED_CHUNK_SIZE | no | 500 | Max keys per subscribe message |
| FEED_RECONNECT_BASE_SECONDS | no | 1.0 | Reconnect backoff base |
| FEED_RECONNECT_MAX_ATTEMPTS | no | 10 | Bounded consecutive reconnect attempts |
| FEED_PAUSE_START / FEED_PAUSE_END | no | (off) | Daily HH:MM window (exchange time, may span midnight, e.g. 20:00 / 08:00) with no feed connection; set both; must not overlap market hours |
| CANDLE_WARMUP_MINUTES | no | 60 | Completed 1m candles required as warm-up |
| CANDLE_GAP_WINDOW_MINUTES | no | 15 | Missing-minute look-back for GAP_DETECTED |
| REGIME_MIN_CANDLES | no | 30 | Completed 1m closes required for regime labelling |
| REGIME_TREND_CONSISTENCY | no | 0.6 | Agreeing-move fraction needed for a trend |
| REGIME_TREND_ATR_MULT | no | 1.5 | Net-move multiple of dispersion for a trend |
| REGIME_RANGING_ATR_MULT | no | 0.8 | Net-move multiple of dispersion for a range |
| REGIME_VOL_EXPANSION | no | 1.5 | Expansion ratio for the uncertain regime |
| REGIME_VOL_IMMEDIATE | no | 2.0 | Expansion ratio switching regimes instantly |
| REGIME_WHIPSAW_ALTERNATION | no | 0.6 | Alternation ratio marking whipsaw |
| REGIME_CONFIRM_CYCLES | no | 2 | Consecutive agreeing evaluations per switch |
| SETUP_LOOKBACK_CANDLES | no | 20 | Completed candles forming reference levels |
| SETUP_BREAKOUT_BUFFER_POINTS | no | 10.0 | Points beyond reference for a valid break close |
| SETUP_RETEST_TOLERANCE_POINTS | no | 10.0 | Retest zone width around the reference |
| SETUP_MAX_RETEST_CANDLES | no | 5 | Candles allowed between break and retest |
| SETUP_EXPIRY_MINUTES | no | 45 | Candidate lifetime after detection |
| SETUP_REJECTION_BUFFER_POINTS | no | 5.0 | Pierce depth for a failed-break candle |
| SETUP_CONFIRM_CANDLES | no | 1 | Confirming completed candles after the break |
| SETUP_MIN_OI_CONTRACTS | no | 5 | OI-change contracts per side for reliable evidence |
| SCORE_V2_WEIGHT_STRUCTURE / _BREAKOUT / _MOMENTUM / _LEG / _ROOM / _MTF / _OPTION / _PARTICIPATION / _VOLATILITY | no | 10 / 15 / 10 / 15 / 15 / 10 / 10 / 10 / 5 | Scoring v2 points per evidence group; must total 100 |
| SCORE_ALERT_THRESHOLD | no | 75.0 | Minimum signal quality (0-100) for alert eligibility |
| SCORE_MIN_DATA_CONFIDENCE | no | 70.0 | Minimum data confidence (available evidence share) |
| STRUCT_SWING_NEIGHBORS / STRUCT_LOOKBACK_SESSIONS | no | 2 / 3 | Fractal swing width; 15m sessions of swings used |
| STRUCT_CLUSTER_ATR / STRUCT_MIN_LEVEL_SCORE / STRUCT_OPENING_RANGE_MINUTES | no | 0.5 / 2.0 / 15 | Level zone width (x ATR), meaningful-zone score, opening range length |
| ROOM_MIN_RATIO / ROOM_TARGET_FRACTION / ROOM_BUFFER_ATR / ROOM_FULL_CREDIT_RATIO | no | 1.0 / 0.6 / 0.25 / 3.0 | Remaining-room gates and score scale |
| LEG_DEVELOPING_ATR / LEG_MATURE_ATR / LEG_EXHAUSTED_ATR / LEG_EMA_STRETCH_ATR | no | 2 / 4 / 6 / 2.5 | Leg maturity thresholds (ATR) |
| LEG_MAX_RETRACEMENT | no | 0.5 | Pullback (fraction of the prior swing) kept inside the leg, so a retest does not restart it. 0 = plain zigzag |
| MTF_MIN_CANDLES / MTF_MAX_AGE_CANDLES / MTF_ALLOW_COUNTER_CONTINUATION | no | 55 / 3 / false | 5m/15m readiness and counter-regime policy |
| BREAKOUT_WEAK_BODY_ATR / BREAKOUT_LATE_SECONDS / BREAKOUT_LATE_EXTENSION_ATR | no | 0.35 / 900 / 1.5 | Breakout quality thresholds |
| HISTORY_SEED_ENABLED / HISTORY_SEED_LOOKBACK_DAYS | no | true / 10 | UNUSED since the VX conversion (no higher-timeframe seeding); safe to leave in `.env` |
| OPTION_LTP_MISMATCH_PERCENT | no | 3.0 | LTP this far outside bid/ask raises a caution (not a rejection) |
| SCORE_MIN_OPTION_CONTRACTS | no | 5 | Premium-change contracts per direction side |
| OPTION_STRIKE_OFFSETS | no | 0,1 | ATM-relative strike offsets (positive = OTM) |
| OPTION_MAX_SPREAD_PERCENT | no | 5.0 | Maximum bid-ask spread as percent of mid |
| OPTION_MIN_BID_QTY | no | 130 | Minimum top-of-book bid and ask quantity |
| OPTION_MIN_VOLUME | no | 1000 | Minimum traded volume today |
| OPTION_MIN_OI | no | 10000 | Minimum open interest when supplied |
| OPTION_MIN_PREMIUM | no | 5.0 | Premium floor (never a ranking criterion) |
| OPTION_MAX_QUOTE_AGE_SECONDS | no | 10.0 | Maximum quote age at evaluation |
| OPTION_EXPIRY_DAY_CUTOFF | no | 14:30 | Expiry-day contracts rejected from this time |
| OPTION_MIN_MINUTES_TO_CLOSE | no | 15 | No evaluation this close to session end |
| OPTION_MIN_ABS_DELTA / OPTION_MAX_ABS_DELTA | no | 0.25 / 0.75 | Delta range, only when Greeks are reliable |
| OPTION_REQUIRE_PREMIUM_CONFIRMATION | no | false | Block when premium is not rising |
| RISK_LAST_ENTRY_TIME | no | 15:00 | No new entries at/after this exchange time |
| RISK_REQUIRED_SEGMENT | no | NSE_FO | Feed segment that must report NORMAL_OPEN |
| RISK_LOTS | no | 1 | Lots used for risk and cost estimates |
| RISK_TARGET_R_MULTIPLE | no | 2.0 | Target distance as multiple of spot risk |
| RISK_MIN_REWARD_RISK | no | 1.3 | Minimum estimated reward/risk after costs |
| RISK_MAX_LOSS_PER_TRADE | no | 5000 | Maximum estimated loss per trade (rupees) |
| RISK_BROKERAGE_PER_ORDER / RISK_FEES_PERCENT / RISK_SLIPPAGE_POINTS | no | 20 / 0.1 / 0.5 | Cost ASSUMPTIONS (estimates only) |
| RISK_MAX_SPOT_DRIFT_POINTS | no | 25 | Refuse to chase beyond this drift from the trigger |
| TELEGRAM_SEND_ENABLED | no | true | false = store alerts but do not send (dry run) |
| TELEGRAM_MAX_ALERT_AGE_SECONDS | no | 600 | Entry alerts older than this are abandoned, never sent late |
| TELEGRAM_LIFECYCLE_NOTICES | no | true | Send Telegram notices for engine start/stop and market open/close |
| MARKET_STATUS_EXCHANGE | no | NFO | Exchange segment polled for market open/close status |
| MARKET_STATUS_POLL_SECONDS | no | 30 | Market status poll interval (minimum 5) |
| TELEGRAM_MAX_ATTEMPTS | no | 8 | Delivery attempts per message before it is abandoned |
| TELEGRAM_RETRY_BASE_SECONDS / TELEGRAM_RETRY_MAX_SECONDS | no | 5 / 120 | Exponential retry backoff and cap |
| TELEGRAM_REQUEST_TIMEOUT_SECONDS | no | 10 | HTTP timeout for each Telegram call |
| OPPORTUNITY_CLOSE_TIME | no | 15:30 | ACTIVE opportunities close as CLOSED_BY_TIME from this time |
| OPPORTUNITY_MAX_PRICE_AGE_SECONDS | no | 30 | Older price observations never trigger an outcome |
| STORE_EVENT_RETENTION_DAYS | no | 30 | Retention for data-quality events, delivered notifications, closed-signal events |
| STORE_SIGNAL_RETENTION_DAYS | no | 365 | Retention for closed signal records and daily counters |


**Variables no longer used by the live pipeline (kept so an existing `.env` still loads):** every `SCORE_*`,
`SETUP_*`, `STRUCT_*`, `ROOM_*`, `LEG_*`, `MTF_*`, `BREAKOUT_*`, `HISTORY_SEED_*`, `REGIME_*` setting and
`ALERT_SCORE_THRESHOLD` configured the old strategy. They are validated but ignored. Still active: Upstox/Telegram,
trading hours, `MAX_DAILY_TRADES`, feed and data-quality settings, `OPTION_*` contract rules, `RISK_*` limits,
`OPPORTUNITY_*` monitoring and `M1_SIGNAL_VALIDITY_SECONDS`.

## Telegram lifecycle notices

Sent through the same persisted queue as signal alerts (retry, restart recovery).

- Engine started (also says if the previous run did not stop cleanly).
- Engine stopped: `docker compose stop` / `down` / SIGTERM, feed failure,
  startup failure (for example an expired token), or unexpected error.
  Failure stops are limited to one notice per hour to avoid crash-loop spam.
- Market opened / closed: based on polling `/v2/market/status/<exchange>`.
  Only a transition seen while running is announced; the first status after
  a start is a baseline, so a restart never repeats "market closed".
- A notice older than `TELEGRAM_MAX_ALERT_AGE_SECONDS` is dropped, not sent late.
- Limits: `kill -9`, OOM kill or power loss cannot announce themselves.
  Set `TELEGRAM_LIFECYCLE_NOTICES=false` to turn all of these off.

## Phase roadmap

Phase 0 skeleton -> 1 Upstox auth/instruments -> 2 WebSocket collector ->
3 candles/data quality -> 4 features -> 5 regime -> 6 setups -> 7 scoring ->
8 option selection -> 9 risk decision -> 10 SQLite operational persistence ->
11 Telegram alerts -> 12 paper operation and VPS deployment.


Each phase is implemented, tested and approved before the next begins.
