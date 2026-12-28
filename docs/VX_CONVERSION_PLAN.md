# VX conversion: architecture review and implementation plan

Branch `vx_2026`, baseline commit `edadb29`, baseline suite: 658 tests passing.
The engine stays **alert-only**: it contains no order-placement code and VX adds none.

## 1. Architecture review (before the change)

Live loop (`main.py::run`, polled every few seconds):

```
Upstox WebSocket -> MarketDataCollector -> CandleBuilder (1m, 5m, 15m, in memory)
   -> data-quality gate
   -> DirectionalSetupEngine  (BREAKOUT_RETEST / FAILED_BREAKOUT_REJECTION candidates)   [OLD STRATEGY]
   -> select_contract         (strike offsets around live ATM, evaluate_contract)        [SHARED]
   -> strategy_assessment     (MTF, leg maturity, room, breakout quality)                [OLD STRATEGY]
   -> score_opportunity       (score v2, threshold 75)                                   [OLD STRATEGY]
   -> risk_manager.decide     (global gates + score/assessment gates + premium plan)     [MIXED]
   -> report_opportunity      (format alert, record signal+opportunity+alert atomically) [MIXED]
   -> OpportunityMonitor      (premium target/stop, underlying invalidation, EOD)        [SHARED]
   -> NotificationDispatcher  (Telegram, retries, outcome messages)                      [SHARED]
SQLite OperationalStore (schema v5, WAL, versioned migrations, auto backup on migrate)   [SHARED]
```

### Component disposition

| Component | Decision | Reason |
|---|---|---|
| Upstox auth/REST, WebSocket, reconnect, instrument master, expiry validation, UniverseManager | keep, untouched | reliable, independent of strategy |
| `CandleBuilder` (completed-candle semantics) | keep | VX needs exactly completed 1m candles |
| `select_contract`, `evaluate_contract` (spread, depth, quote age, expiry) | keep | duck-typed on the candidate (direction, id, expiry check) |
| `DirectionalSetupEngine`, `intelligence/breakout*`, `failed_breakout`, `oi_unwinding` | **disabled** (not referenced by the live path) | old S1-style setup detection |
| `strategy_assessment`, `market_structure`, `mtf_context`, `leg_maturity`, higher-timeframe seeding | **disabled** | old context gates |
| `opportunity_scoring` (v2) | **disabled** | VX has no score; no score gate in the decision path |
| `risk_manager.decide` | kept for legacy tests only; **replaced in the live path** by `risk/vx_decision.py` | the old function embeds score and assessment gates |
| `risk_manager` shared pieces (`RiskSettings`, `RiskPlan`, `SignalDecision`, `estimate_costs`) | reused | same money/cost model and downstream persistence shape |
| `OpportunityMonitor` | kept; VX stores an invalidation level and no reference level, so only premium target, premium stop, underlying invalidation and EOD apply | VX has no breakout reference to reclaim |
| `OperationalStore` | extended by additive **schema v6** migration | needs strategy name, VX candle details and a funnel table |
| Telegram dispatcher, formatter safety checks | kept; new VX alert text builder | required alert fields |
| Docker, healthcheck, logging | kept; Dockerfile gets one new `COPY` | new package |

## 2. Implementation plan

1. `strategy/vx.py`: pure VX engine over completed 1m candles (no I/O, no clock, no broker).
2. `risk/vx_decision.py`: global hard gates (data, segment, hours, daily limit, expiry), contract
   validation, premium-based plan (stop from the contract's feed delta and the VX underlying stop,
   target = entry + 2 x premium risk), duplicate and averaging-down protection. Blocks with a stated
   reason when a reliable premium plan cannot be built.
3. Schema v6: `opportunities.strategy`, table `vx_signals` (every detected setup and its disposition),
   table `manual_executions` (optional manual trade log). Backup file created by the existing migrator.
4. `notifications/vx_alert.py`: VX alert text with all required fields and the existing safety scan.
5. `main.py`: replace the candidate/assessment/score/decision block with the VX pipeline.
6. Config: frozen VX parameters as code constants (`VXSettings`), only operational knobs via env.
7. Historical replay harness `scripts/vx_replay.py` and a Dec 28 regression test (real Upstox candles).
8. Tests for each unit, store migration and restart recovery, formatter, wiring; update wiring tests
   that asserted the old pipeline (each change documented, none silently removed).
9. Documentation, `.env.example`, Dockerfile, deployment runbook.

## 3. Frozen VX rules (source: `/tmp/research/vx.py` `vx_signals`, `sim.run`)

* N = 10 prior candles; expansion when range >= K x mean prior-10 range, K = 2.0.
* The expansion candle's high (low) breaks the prior-10 high (low); it closes in the outer third
  (close location >= 2/3 for up, <= 1/3 for down).
* Next completed candle R: CONTINUE (up): `R.close > X.close` and `R.low > X.mid`; REJECT (up):
  `R.close < X.mid` or (`R.high >= X.high` and `R.close < X.close` and R closes in its lower half);
  mirror for down. CONTINUE is tested first, so one expansion never yields two signals.
* Stops (underlying): CONTINUE = X midpoint -/+ 0.25 ATR(R); REJECT = extreme of X and R +/- 0.25 ATR(R).
  The distance from the entry price to the stop is clamped to 1-4 ATR: below 1 ATR the stop is moved
  to 1 ATR, above 4 ATR the signal is skipped. ATR is Wilder(14), seeded with the first true range.
* Signals only for expansion candles starting 09:30 or later, and only when the confirmation candle
  starts no later than 14:45. At least N candles of the session must exist before the expansion candle.
* Target 2R. Entry = open of the candle after R (live: the alert is raised at R's close).

## 4. Known design consequences (documented, not hidden)

* Premium stop/target come from the contract's feed delta; if delta, ask or a positive stop premium is
  unavailable the alert is blocked and the reason is recorded in `vx_signals`.
* The research simulation exits on underlying stop/target; the engine exits on the first of premium
  target, premium stop, or underlying invalidation. Outcomes will differ from the research replay.
* The research one-position lock ended when the simulated trade exited; the live lock ends when the
  opportunity reaches a terminal status.
* `MAX_DAILY_TRADES` (default 2) is preserved and will bind: VX produced up to 6 executed trades on
  Dec 28 in research.
* The Jan-Nov research found no repeatable edge for VX (see the final report).

## 5. Deployment runbook (NOT executed; run only after review and approval)

Run on the VPS inside the project directory (the one containing `docker-compose.yml`).
Nothing below uses `down -v`, `volume rm`, `prune` or any command that deletes the data volume.

```bash
# 0. Know what is running and what version the database is at
docker compose ps
docker compose exec -T engine python main.py --store-status

# 1. Consistent database snapshot BEFORE deploying (sqlite backup API; safe with WAL, engine can keep running)
docker compose exec -T engine python - <<'PY'
import sqlite3, datetime as dt
src = sqlite3.connect("/data/operational.sqlite3")
dst = sqlite3.connect("/data/operational.pre-vx-%s.sqlite3" % dt.datetime.now().strftime("%Y%m%d-%H%M%S"))
src.backup(dst); dst.close(); src.close(); print("snapshot written")
PY
docker compose exec -T engine ls -la /data

# 2. Update the code on the VPS (same project directory), keep .env as is, then add the one new optional variable
git fetch && git checkout vx_2026 && git pull          # or copy the reviewed files
grep -q '^VX_SIGNAL_VALIDITY_SECONDS=' .env || echo 'VX_SIGNAL_VALIDITY_SECONDS=120' >> .env

# 3. Rebuild and restart the engine only AFTER you approve (the data volume is kept)
#    The first start migrates the database 5 -> 6 and leaves operational.sqlite3.bak-v5 next to it.
docker compose up -d --build

# 4. Verify
docker compose ps                                              # healthy
docker compose logs --since 5m engine | grep -E "Operational store|Expiry selection|VX_SIGNAL|Pipeline health"
docker compose exec -T engine python main.py --store-status    # schema version 6
docker compose exec -T engine python scripts/vx_funnel.py      # counters (all zero at first)
```

Rollback: `git checkout edadb29 && docker compose up -d --build`. The old code refuses a database it does not
understand ("schema version 6 is newer than this application supports"), so for a rollback restore the
snapshot or the `operational.sqlite3.bak-v5` file first:
`docker compose stop engine`, copy the chosen backup over `/data/operational.sqlite3` (and remove any
`-wal`/`-shm` files next to it), then start the old build.
