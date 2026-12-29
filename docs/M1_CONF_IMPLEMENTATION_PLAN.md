# M1-CONF: implementation plan

Branch: `M1-CONF` (starting commit `88d7f895a92ae6e0fa57771f7663e75f01ec0b99`, clean tree).
Status: implementation, integration, replay and migration test on a database copy done.
Docker build NOT run (owner instruction: no Docker or deployment actions). Nothing is deployed or committed.

## 0. Source of truth and its gap

The task names `/tmp/research/early/models.py` as the frozen source. That file is not
on this machine, so its checksum cannot be verified and it cannot arbitrate between
readings of the spec. This plan therefore treats the written task specification as
the rule source and lists every point where the spec defers to the code
("verify against the source") as an open decision in section 6, each with a
proposed default.

Consequence: until the open decisions are confirmed, the replay cannot be claimed to
reproduce the historical research results. It will show what the production module
does with the spec rules, nothing more.

Known docstring discrepancy (from the spec): the research docstring says "no setup
bar in the prior 5 bars", but the executable code checks only the previous bar.
The implementation follows the code (previous bar only). This goes in the module
docstring, README and final report.

## 1. Current architecture (VX on this branch)

| Layer | Module | M1-CONF disposition |
|---|---|---|
| Candles, collector, data quality, feed window | `data/*` | Reuse unchanged |
| Contract selection, quote views, expiry | `options/*` | Reuse unchanged |
| Shared money/cost model, `RiskSettings`, `SignalState` | `risk/risk_manager.py` | Reuse unchanged |
| Strategy | `strategy/vx.py` (`VXEngine`, `wilder_atr`, `clamp_stop`) | Not imported by the live path |
| Strategy risk decision | `risk/vx_decision.py` (`decide_vx`, imports `strategy.vx`) | Not imported; replaced |
| Reporting / opportunity creation | `signals/vx_reporting.py` | Not imported; replaced |
| Lifecycle table | `vx_signals` (schema v6) | Kept untouched for history |
| Opportunity monitor, Telegram, dispatcher | `signals/opportunity_monitor.py`, `notifications/*` | Reuse unchanged |
| Live loop | `main.py` lines ~799-1175 (VX pipeline) | Rewired to M1-CONF |
| Tools | `scripts/vx_replay.py`, `scripts/vx_funnel.py` | Kept; M1 equivalents added |

VX files stay in the tree as unused history. No M1 module imports anything from
`strategy.vx`, `risk.vx_decision` or `signals.vx_reporting`. A test enforces this.

## 2. Rule mapping (spec -> production)

All rules live in `strategy/m1_conf.py` as `M1Settings` frozen constants.
Notation: `rng = high - low`, `ATR` = Wilder(14), `EMA` = EMA20 of closes,
`k` = 0-based bar index within the session.

| # | Rule | Bullish | Bearish (mirror) | Production function |
|---|---|---|---|---|
| R1 | Stretch | `(EMA - close) / ATR >= 2.0` | `(close - EMA) / ATR >= 2.0` | `is_setup_bar` |
| R2 | Wick | `(min(open,close) - low) / rng >= 0.5` | `(high - max(open,close)) / rng >= 0.5` | `is_setup_bar` |
| R3 | Close location | `(close - low) / rng >= 0.6` (top 40%) | `(close - low) / rng <= 0.4` | `is_setup_bar` |
| R4 | Size | `rng >= 0.8 * ATR` | same | `is_setup_bar` |
| R5 | Session warm-up | `k >= 25` (see D3) | same | `is_setup_bar` |
| R6 | First of run | previous bar is not a raw setup bar of the same direction (code behaviour, not docstring) | same | `detect_setup` |
| R7 | Confirmation window | bars `s+2 .. s+5` inclusive; never `s+1` | same | `M1Engine.step` |
| R8 | Confirmation | `close[i] > high[s]` and `close[i-1] > high[s]` | `close[i] < low[s]` and `close[i-1] < low[s]` | `M1Engine.step` |
| R9 | Cancellation | any bar after `s` with `close < low[s]` | `close > high[s]` | `M1Engine.step` |
| R10 | Order on one bar | cancellation checked before confirmation (see D5) | same | `M1Engine.step` |
| R11 | Expiry | no confirmation by `s+5` -> `EXPIRED`, terminal | same | `M1Engine.step` |
| R12 | Raw stop | `min(low[s..c]) - 0.25 * ATR[c]` | `max(high[s..c]) + 0.25 * ATR[c]` | `raw_stop` |
| R13 | Stop clamp | distance from entry clamped to [1, 4] ATR[c] (see D8) | same | `clamp_stop` (M1 copy) |
| R14 | Cooldown | 10 completed bars per direction, independent (see D6) | same | `M1Engine` + store |
| R15 | ATR | Wilder 14, first bar seeds with its range, TR uses prior close across days | same | `wilder_atr` (M1 copy) |
| R16 | EMA | `ema = close[0]`; `ema += (2/21) * (close - ema)`; carried across days | same | `ema_series` |
| R17 | Signal time | close of confirmation bar = `start[c] + 1 min` | same | `M1Signal.signal_time` |

`wilder_atr` and `clamp_stop` are copied into `strategy/m1_conf.py` rather than
imported from `strategy/vx.py`, to meet the no-cross-dependency rule. Tests pin the
copies to identical output on shared fixtures.

## 3. Components to build

1. `strategy/m1_conf.py`: pure module, no I/O.
   - `M1Settings`, `CandleView`, `M1Setup` (armed state), `M1Signal`, `M1Event`
     (ARMED / CANCELLED / EXPIRED / CONFIRMED with reason).
   - `ema_series`, `wilder_atr`, `is_setup_bar`, `raw_stop`, `clamp_stop`.
   - `M1Engine.step(candles, state) -> (events, new_state)`: evaluates only the
     newest completed candle, deterministic, takes and returns explicit state so the
     caller persists it. `detect_signals(candles)` replays a whole series through
     the same `step`, so replay and live share one code path.
2. `risk/m1_decision.py`: `decide_m1`, same gate order as `decide_vx` (data quality,
   segment, hours/last entry, daily limit, expiry tradable; freshness, spot, stop
   clamp, contract, ask, delta, premium stop; drift, costs/RR, per-trade loss,
   duplicate, averaging down). Imports only `risk.risk_manager`, `options.expiry`
   and `strategy.m1_conf`. No control is loosened; thresholds come from the same
   `RiskSettings`.
3. `signals/m1_reporting.py`: creates the opportunity, queues the Telegram alert,
   writes `strategy='M1-CONF'` on the opportunity row.
4. `data/operational_store.py`: schema v7 (additive; v6 tables untouched, backup
   `.bak-v6` made by the existing migration path).
   - `m1_setups`: setup_id PK, strategy, trading_date, direction, setup_start,
     setup OHLC, ema20, atr, bar_index, status (`ARMED`, `CANCELLED`, `EXPIRED`,
     `ALERTED`, `VALIDATION_REJECTED`, `RISK_BLOCKED`, `SKIPPED_ACTIVE`),
     status_at, status_reason, confirmation_start + OHLC, confirmation_atr,
     raw_stop, clamped_stop, signal_time, opportunity_id FK.
   - `m1_cooldowns`: direction PK, last_signal_start. Written in the same
     transaction as the confirmation so a crash cannot drop one without the other.
   - Methods: `arm_m1_setup`, `transition_m1_setup` (guards: only ARMED moves, a
     terminal row never changes), `armed_m1_setups`, `m1_cooldowns`, `m1_funnel`.
5. `config.py`: `M1Config` (signal validity seconds only; strategy constants are
   not configurable). `VXConfig` removed from `AppConfig` on this branch; a
   leftover `VX_*` env var is ignored, not an error, so the production `.env` needs
   no edit.
6. `main.py`: replace the VX block with: collect -> completed candles ->
   `M1Engine.step` -> persist events -> `select_contract` -> `decide_m1` ->
   `report_m1_signal` -> Telegram -> `OpportunityMonitor` (unchanged). Startup
   restores armed setups and cooldowns from SQLite, expires any armed setup whose
   window passed while down, and never re-alerts an ALERTED row.
7. `scripts/m1_replay.py`, `scripts/m1_funnel.py`: replay and funnel report.
8. `README.md`: M1-CONF section with the rule table, the docstring discrepancy and
   the open decisions as resolved.

## 4. Restart and warm-up

- EMA20 and ATR carry across days, so their values depend on how much history is
  loaded. On startup the engine loads N prior sessions of 1-minute candles via
  `data/history.py` and computes indicators from the first loaded close. Replay uses
  the same N. N is decision D9.
- Armed setups store `setup_start` and the window is computed from candle
  timestamps, not wall time, so a restart cannot extend or reset it.
- Idempotency: setup_id = `M1-YYYYMMDD-HHMM-UP|DN`; the confirmation transition is
  a guarded update `WHERE status='ARMED'`, so a replayed candle after restart
  cannot alert twice.

## 5. Validation plan

| Stage | What | Pass criterion |
|---|---|---|
| Unit | each rule R1-R17, both directions, exact boundaries (2.0 ATR, 0.5 wick, 0.6/0.4 close, 0.8 ATR, k=24/25, s+1 rejected, s+2 and s+5 accepted, s+6 expired, stop at exactly 1 and 4 ATR) | all pass |
| Mirror | bearish result equals bullish result on price-negated candles | identical events |
| Lifecycle | arm, cancel, expire, confirm; terminal states immutable | all pass |
| Restart | kill between arm and confirm, between confirm and alert, during cooldown | no lost setup, no duplicate alert, window and cooldown unchanged |
| Isolation | AST test: no M1 or `main.py` import of `strategy.vx`, `risk.vx_decision`, `signals.vx_reporting`; no `ACTIVE_STRATEGY` anywhere | pass |
| Replay | `scripts/m1_replay.py` on `tests/fixtures` and `research_dec29/raw.json` | deterministic; live-step and batch give identical events |
| Regression | full `pytest`; VX-wiring tests updated to assert M1 wiring | green |
| Migration | v6 -> v7 on a COPY of `operational.sqlite3` | row counts of every v6 table unchanged |
| Docker | `docker build` only; `--check-config` and `--store-status` in a throwaway container against the copy | exit 0 |

Not done: deploy, restart of the production container, edits to the production
`.env`, `docker-compose.yml` or the real `operational.sqlite3`.

## 6. Open decisions (need confirmation; the frozen code would have settled these)

| ID | Question | Proposed default |
|---|---|---|
| D1 | Boundary comparisons for R1-R4: `>=` or `>`? | `>=` everywhere, as the spec writes R1 |
| D2 | ATR for R1/R4: at the setup bar or the bar before it? | at the setup bar |
| D3 | "25 bars elapsed": 0-based `k >= 25` (26th bar, 09:40) or `k >= 24`? | `k >= 25` |
| D4 | R6 "previous bar is a setup": the full R1-R5 test, or R1-R4 without warm-up? | full R1-R5 test |
| D5 | Same bar both cancels and confirms: possible only if bullish close < low and > high, which cannot happen; ordering still fixed as cancel-first. Does cancellation apply to `s+1`? | yes, any bar after `s` |
| D6 | Cooldown: next same-direction signal allowed at `c + 10` or `c + 11`? Does it block new setups, or only signals? | blocks signals; allowed from `c + 10` (signal bar counted as bar 0) |
| D7 | While one setup is armed, can a new same-direction setup arm (replace, or coexist)? Can opposite directions be armed at once? | one armed setup per direction; a new same-direction setup is ignored while one is armed; directions independent |
| D8 | Stop over 4 ATR: existing `clamp_stop` SKIPS the signal; the spec says "clamped to 1-4 ATR". Clamp to 4 ATR or skip? | RESOLVED: clamp to 4 ATR (see decision status) |
| D9 | Entry price for the clamp: confirmation close? Warm-up history length N? | confirmation close; N = 5 sessions |
| D10 | Can a window cross the session end, and is there a last-confirmation time (VX used 14:45)? | setups expire at session end; no extra time rule beyond the existing last-entry risk gate |
| D11 | Does cooldown start on every strategy signal or only on ALERTED ones? | RESOLVED: only ALERTED (P3) |
| D12 | The task text stops at section 6 ("Stop"). Sections 7+ (replay format, report contents) are missing. | follow this plan's section 5 |

### Decision status (all resolved by the owner)

| ID | Decision |
|---|---|
| D1 | Inclusive `>=` wherever the spec says "at least"; exact mirrored comparisons for bearish. |
| D3 | Count completed regular-session candles from the session open; a setup needs 25 before it. |
| D4 | Previous bar only (research code behaviour, not the "prior 5 bars" docstring). |
| D6 | Signal candle not counted; the next 10 completed candles cannot produce a same-direction signal; persisted. |
| D7 | One armed setup per direction; the first is kept; directions independent. |
| D8 | Stop distance clamped to [1, 4] ATR; never skipped. |
| D9 | At least 5 prior sessions of 1-minute candles before any setup; EMA20 and ATR14 carried across sessions. Replay uses the same rule. |
| D12 | Only documented rules; ambiguities are asked, not invented. |
| P1 (D2) | EMA20 and ATR are read at the setup candle. |
| P2 (D10) | An armed setup expires when the trading session ends. |
| P3 (D11) | The cooldown starts only when the signal passed contract validation and risk checks and its alert was recorded. Validation failures and risk blocks do not consume it. The engine never starts it; the integration layer applies `M1State.with_alert` in the same database transaction that records the alert. |
| P4 | A confirmation inside the cooldown is stored as `CANCELLED` with reason `COOLDOWN_BLOCKED`. No extra status. |
| P5 | After cancellation or expiry, a new setup can arm on the same candle, subject to every setup rule including the previous-bar rule. |
| P6 | The 1-4 ATR clamp is measured from the confirmation close; the stop is `min(low[s..c]) - 0.25 ATR(c)` (bullish) before the clamp. |
| Order | On one candle: cancellation, then confirmation (setup+2..setup+5 inclusive), then expiry. A valid confirmation on setup+5 is accepted, not expired (explicit test). |

D5: a bullish candle cannot both close below the setup low and above the setup high,
so cancel-versus-confirm ordering never changes a result; cancellation is checked first.

## 7. Order of work

1. Confirm D1-D12 (or supply `models.py` and its full SHA-256).
2. `strategy/m1_conf.py` + unit, mirror and boundary tests.
3. Store v7 + lifecycle and restart tests.
4. `risk/m1_decision.py`, `signals/m1_reporting.py`, `config.py`.
5. `main.py` rewire + isolation and wiring tests.
6. Replay, migration on a copy, Docker build, controlled validation.
7. README and implementation report. Commit on `M1-CONF` only, no push unless asked.

## 8. Integration as built

- Interim state: a confirmed signal keeps status `ARMED` with its confirmation columns
  filled until the alert decision (no extra status). A CHECK constraint makes every
  decision status impossible without a confirmation.
- Validity elapsed without an alert -> `VALIDATION_REJECTED` (freshness is a validation
  check) unless a risk check blocked it (`RISK_BLOCKED`). `EXPIRED` is only the
  confirmation-window expiry.
- While a signal awaits its decision, the engine does not evaluate later candles, so the
  P3 cooldown is always known before it can matter.
- History: `data.history.fetch_seed_candles` (14 calendar days, 1-minute). Exchange
  candles override feed-built ones; evaluation waits for a gap-free session and an
  exchange copy of the startup minute (intraday re-fetch every 30 s while waiting).
- First run on a database, or first poll of a new day: today's completed candles are
  evaluated from the open. Old signals produced by that catch-up fail the freshness check.
- Replay check of D9: across 33 days, a replay starting only 5 sessions earlier produced
  identical events and stops to a 39-session replay.
