"""CLI feed-health report for the live market-data collector.

Runs the Phase 2 collector against the live Upstox v3 feed for a short,
configurable duration and prints connection state, subscription verification,
per-instrument staleness and traffic counters. Nothing is persisted.

Usage (inside the project virtual environment, with .env configured):
    python scripts/data_health.py --duration 20
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import sys
import threading
from zoneinfo import ZoneInfo

sys.path.insert(0, ".")

from broker import instruments
from options.expiry import parse_clock
from broker.upstox_client import UpstoxClient
from config import ConfigError, load_config
from data.candle_builder import CandleBuilder
from data.collector import MarketDataCollector
from data.history import fetch_seed_candles
from data.data_quality import DataQualityMonitor, InstrumentInputs, data_gate
from features import build_feature_snapshot, summarize_snapshot
from intelligence.market_regime import (
    MarketRegimeClassifier,
    RegimeInputs,
    thresholds_from_config,
)
from intelligence.directional_engine import DirectionalSetupEngine
from intelligence.setup_schema import setup_thresholds_from_config
from intelligence.mtf_context import HigherTimeframeSeeds
from intelligence.strategy_assessment import assess_candidate, build_market_context
from intelligence.strategy_settings import strategy_settings_from_config
from intelligence.opportunity_scoring import (
    build_scoring_contexts,
    score_opportunity,
    scoring_settings_from_config,
)
from options.contract_selector import select_contract
from options.option_evaluator import (
    build_quote_views,
    evaluate_contract,
    option_settings_from_config,
)
from risk.risk_manager import RiskInputs, decide, risk_settings_from_config
from signals.signal_manager import InMemorySignalState
from main import logger, setup_logging





def fmt_result(result) -> str:
    if result.available:
        return f"available value={result.value}"
    return f"unavailable ({result.detail})"


def snapshot_summary_items(snapshot, group: str):
    summary = summarize_snapshot(snapshot)
    return list(summary[group].items())


def main() -> int:
    parser = argparse.ArgumentParser(description="Upstox feed health report")
    parser.add_argument(
        "--duration", type=float, default=20.0,
        help="Seconds to keep the live feed connected before reporting.",
    )
    args = parser.parse_args()

    try:
        config = load_config()
    except ConfigError as exc:
        print(f"Startup aborted: {exc}", file=sys.stderr)
        return 2
    setup_logging("WARNING", config.log_dir)

    rest = UpstoxClient(config.upstox.access_token)
    try:
        discovery_now = dt.datetime.now(ZoneInfo(config.trading.timezone))
        universe = instruments.discover_universe(
            client=rest,
            index_name=config.monitoring.index_name,
            as_of=discovery_now.date(),
            strike_span=config.monitoring.strike_span,
            now=discovery_now,
            session_close=parse_clock(config.trading.market_close),
        )
    except Exception as exc:
        print(f"Instrument discovery failed: {exc}", file=sys.stderr)
        return 4

    keys = [universe.underlying_index.instrument_key] + universe.monitoring_instrument_keys
    collector = MarketDataCollector.live(
        rest_client=rest,
        instrument_keys=keys,
        mode=config.feed.mode,
        stale_after_seconds=config.feed.stale_after_seconds,
        chunk_size=config.feed.chunk_size,
        reconnect_base_seconds=config.feed.reconnect_base_seconds,
        reconnect_max_attempts=config.feed.reconnect_max_attempts,
        timezone_name=config.trading.timezone,
    )

    builders = {
        key: CandleBuilder(
            instrument_key=key,
            timezone_name=config.trading.timezone,
            session_open=config.trading.market_open,
            session_close=config.trading.market_close,
        )
        for key in keys
    }

    def feed_builder(instrument_key: str, fields: dict) -> None:
        target = builders.get(instrument_key)
        if target is not None:
            target.add_observation(
                fields.get("exchange_ts_ms"),
                fields.get("ltp"),
                fields.get("volume_today"),
            )

    collector.attach_observer(feed_builder)
    quality_monitor = DataQualityMonitor(
        warmup_minutes=config.data_quality.warmup_minutes,
        gap_window_minutes=config.data_quality.gap_window_minutes,
        stale_after_seconds=config.feed.stale_after_seconds,
    )

    stop = threading.Event()
    prior_option_quotes: dict[str, object] = {}

    async def run_with_deadline() -> None:
        task = asyncio.get_running_loop().create_task(
            asyncio.to_thread(collector.run, stop)
        )
        await asyncio.sleep(args.duration)
        # Capture an in-session prior observation set for change metrics.
        prior_option_quotes.update(
            {
                key: collector.quote(key)
                for key in universe.monitoring_instrument_keys
                if collector.quote(key) is not None
            }
        )
        await asyncio.sleep(1.5)  # let any further updates land
        stop.set()
        await asyncio.wait_for(task, timeout=15)

    try:
        asyncio.run(run_with_deadline())
    except Exception as exc:
        print(f"Collector run failed: {exc}", file=sys.stderr)
        return 5

    health = collector.health_snapshot()
    print("=== FEED HEALTH REPORT ===")
    print(f"expiry: {universe.expiry.isoformat()}  "
          f"atm_strike: {universe.atm_strike:g}  "
          f"strike_interval: {universe.strike_interval:g}  "
          f"lot_size: {universe.lot_size}")
    print(f"connection_state: {health['connection_state']}")
    print(f"expected_subscriptions: {health['expected_subscriptions']}")
    print(f"verified_subscriptions: {health['verified_subscriptions']}")
    print(f"quotes_stored: {health['quotes_stored']}")
    print(f"stale_after_seconds: {health['stale_after_seconds']}")
    stale = health["stale_instrument_keys"]
    print(f"stale_instrument_keys: {len(stale)}"
          + (f" e.g. {stale[:5]}" if stale else ""))
    print(f"segment_statuses: {health['segment_statuses']}")
    print(f"last_frame_age_seconds: {health['last_frame_age_seconds']}")
    print("stats:")
    for key, value in health["stats"].items():
        print(f"  {key}: {value}")
    index_key = universe.underlying_index.instrument_key
    exchange_now = dt.datetime.now(ZoneInfo(config.trading.timezone))
    for target in builders.values():
        target.complete_as_of(exchange_now)

    index_builder = builders[index_key]
    last_candle = (
        index_builder.candles("1m")[-1]
        if index_builder.candles("1m")
        else None
    )
    print("=== CANDLE / DATA-QUALITY REPORT (in-memory only) ===")
    candle_summary = index_builder.summary()
    print(
        f"index candles: completed_1m={candle_summary['completed_1m']} "
        f"forming={candle_summary['forming']} "
        f"gaps={candle_summary['gap_minutes']} "
        f"5m={len(index_builder.candles('5m'))} "
        f"15m={len(index_builder.candles('15m'))}"
    )
    if last_candle is not None:
        print(
            f"index last completed 1m candle: start={last_candle.start.isoformat()} "
            f"O={last_candle.open} H={last_candle.high} L={last_candle.low} "
            f"C={last_candle.close} volume={last_candle.volume}"
        )
    else:
        print("index last completed 1m candle: none (no in-session updates)")

    def quality_inputs(key: str) -> InstrumentInputs:
        quote = collector.quote(key)
        builder = builders[key]
        return InstrumentInputs(
            quote_present=quote is not None,
            ltp_valid=bool(quote is not None and quote.ltp and quote.ltp > 0),
            last_update_age_seconds=collector.quote_age_seconds(key),
            completed_1m_candles=builder.completed_1m_count(),
            recent_gap_minutes=builder.recent_gap_count(
                config.data_quality.gap_window_minutes, exchange_now
            ),
        )

    sample_keys = [index_key] + universe.monitoring_instrument_keys[:2]
    results = {
        key: quality_monitor.evaluate(key, quality_inputs(key))
        for key in sample_keys
    }
    for key, result in results.items():
        print(f"data_quality[{key}]: {result.state.value} ({result.reasons[0]})")
    allowed, blocking = data_gate(results)
    print(f"signal data gate (sample instruments): allowed={allowed}")
    if not allowed:
        for key, reasons in blocking.items():
            print(f"  blocked[{key}]: {reasons[0]}")

    snapshot = build_feature_snapshot(
        index_candles_1m=index_builder.candles("1m"),
        index_quote=collector.quote(index_key),
        option_contracts=universe.monitored_contracts,
        option_quotes_current={
            key: collector.quote(key)
            for key in universe.monitoring_instrument_keys
        },
        option_quotes_prior=prior_option_quotes or None,
    )
    print("=== FEATURE SNAPSHOT (in-memory only) ===")
    for group in ("price_features", "volatility_features"):
        for name, line in snapshot_summary_items(snapshot, group):
            print(f"{group}[{name}]: {line}")
    print(f"chain_pcr: {fmt_result(snapshot.chain.pcr)}")
    print(f"chain_coverage: {snapshot.chain.coverage}")
    atm_row = min(
        snapshot.chain.strikes,
        key=lambda r: abs(r.strike - universe.atm_strike)
        if r.option_type == "CE" else float("inf"),
        default=None,
    )
    if atm_row is not None:
        print(f"chain_atm_ce: strike={atm_row.strike:g} "
          f"oi={atm_row.oi} oi_change={atm_row.oi_change} "
          f"premium={atm_row.premium} premium_change={atm_row.premium_change}")

    regime_classifier = MarketRegimeClassifier(thresholds_from_config(config))
    regime = regime_classifier.evaluate(
        RegimeInputs.from_parts(
            closes=[c.close for c in index_builder.candles("1m")],
            price_features=snapshot.price,
            volatility_features=snapshot.volatility,
        )
    )
    print("=== MARKET-REGIME REPORT (classification only; never a signal) ===")
    print(f"regime: {regime.regime}")
    print(f"previous_regime: {regime.previous_regime}")
    print(f"held_by_hysteresis: {regime.held_by_hysteresis}")
    available_count = sum(
        1 for value in regime.data_available.values() if value
    )
    print(
        f"data_available: {available_count}/{len(regime.data_available)} "
        f"inputs ({', '.join(sorted(regime.data_available))})"
    )
    for line in regime.evidence:
        print(f"  - {line}")

    setup_engine = DirectionalSetupEngine(setup_thresholds_from_config(config))
    candidates = setup_engine.evaluate(
        index_builder.candles("1m"),
        chain_metrics=snapshot.chain,
        exchange_now=exchange_now,
    )
    print("=== DIRECTIONAL SETUP REPORT (in-memory candidates only) ===")
    print(f"active_candidates: {len(candidates)}")
    for candidate in candidates:
        print(
            f"  candidate {candidate.direction} {candidate.setup_type}: "
            f"reference={candidate.reference_level:g} "
            f"entry_trigger={candidate.entry_trigger:g} "
            f"invalidation={candidate.invalidation_level:g} "
            f"detected={candidate.detected_at.isoformat()} "
            f"expiry={candidate.expiry.isoformat()}"
        )
        for line in candidate.evidence:
            print(f"    - {line}")
    print("detector rejections (sample):")
    for reason in setup_engine.last_reasons[:4]:
        print(f"  - {reason}")

    strategy_settings = strategy_settings_from_config(config)
    seeds = HigherTimeframeSeeds()
    for interval in (5, 15):
        seed = fetch_seed_candles(
            rest, index_key, interval, exchange_now, config.trading.timezone,
            config.trading.market_open, config.trading.market_close,
            config.strategy.seed_lookback_days,
        )
        if seed.ok:
            seeds.seed(seed.timeframe, seed.candles, seed.detail, seed.session_closes)
        print(f"history seed {seed.timeframe}: ok={seed.ok} {seed.detail}")
    atr_feature = snapshot.price["atr"]
    atr_value = float(atr_feature.value) if atr_feature.available else None
    ema20_feature = snapshot.price["ema20"]
    ema20_value = float(ema20_feature.value) if ema20_feature.available else None
    today_1m = [
        c for c in index_builder.candles("1m") if c.start.date() == exchange_now.date()
    ]
    market_context = build_market_context(
        seeds, index_builder.candles("5m"), index_builder.candles("15m"), today_1m,
        atr_value, exchange_now, strategy_settings, config.trading.market_open,
    )
    print("=== STRATEGY CONTEXT REPORT (in-memory) ===")
    print(f"structure: ready={market_context.structure.ready} {market_context.structure.reason}")
    for level in market_context.structure.levels[:12]:
        print(f"  level {level.price:g} score={level.score:g} sources={list(level.sources)}")
    print(f"5m: {market_context.tf5.trend} ({market_context.tf5.reason})")
    print(f"15m: {market_context.tf15.trend} ({market_context.tf15.reason})")
    index_quote_now = collector.quote(index_key)
    spot_now = (
        float(index_quote_now.ltp) if index_quote_now is not None and index_quote_now.ltp else None
    )
    assessments_by_type = {}
    for candidate in candidates:
        option_type = "CE" if candidate.direction == "BULLISH" else "PE"
        if option_type not in assessments_by_type:
            assessments_by_type[option_type] = assess_candidate(
                option_type, candidate, market_context, spot_now, atr_value, ema20_value,
                today_1m, None, exchange_now,
                dt.time.fromisoformat(config.trading.market_open), strategy_settings,
            )
            print(f"assessment: {assessments_by_type[option_type].log_line()}")
    if not assessments_by_type:
        print("assessment: no directional candidate to assess")
    scoring_settings = scoring_settings_from_config(config)
    print("=== OPPORTUNITY SCORE REPORT (in-memory; ranking evidence, not a probability) ===")
    for scoring_direction in ("CE", "PE"):
        index_quote = collector.quote(index_key)
        last_close = (
            float(index_quote.ltp)
            if index_quote is not None and index_quote.ltp
            else None
        )
        score = score_opportunity(
            config=scoring_settings,
            **build_scoring_contexts(
                scoring_direction, snapshot, regime, candidates, last_close,
                assessment=assessments_by_type.get(scoring_direction),
                strategy_settings=strategy_settings,
            ),
        )
        print(
            f"{score.direction}: raw={score.raw_score:g} "
            f"signal_quality={score.normalized_score:g} band={score.band} "
            f"data_confidence={score.coverage_percent:g}% "
            f"eligible_by_score={score.alert_eligible_by_score} "
            f"version={score.scoring_version}"
        )
        print(f"  unavailable_components: {score.unavailable_components}")
        for name, component in score.component_scores.items():
            state = "available" if component.available else "unavailable"
            print(
                f"  component[{name}]: earned={component.earned:g}/"
                f"{component.maximum:g} ({state}) - {component.detail}"
            )
        print("  explanations (sample):")
        for line in score.explanations[:3]:
            print(f"    - {line}")
    option_settings = option_settings_from_config(config)
    option_keys = universe.monitoring_instrument_keys
    quote_views = build_quote_views(
        option_keys,
        quote_lookup=collector.quote,
        age_lookup=collector.quote_age_seconds,
        prior_lookup=prior_option_quotes.get,
    )
    print("=== OPTION CONTRACT REPORT (in-memory) ===")
    selections = [
        select_contract(
            candidate=candidate,
            contracts=universe.monitored_contracts,
            atm_strike=universe.atm_strike,
            strike_interval=universe.strike_interval,
            active_expiry=universe.expiry,
            quote_views=quote_views,
            exchange_now=exchange_now,
            settings=option_settings,
        )
        for candidate in candidates
    ]
    if not selections:
        print("contract selection: not attempted (no directional setup candidate)")
    for selection in selections:
        chosen = selection.selected.trading_symbol if selection.selected else "NONE"
        print(f"selection for {selection.setup_candidate_id}: {chosen}")
        for line in selection.reasons:
            print(f"  - {line}")
    print(
        "diagnostic quality probe (ATM contracts, NOT a selection and NOT tied "
        "to any setup):"
    )
    for probe_type in ("CE", "PE"):
        probe = next(
            (
                c for c in universe.monitored_contracts
                if c.option_type == probe_type and c.strike == universe.atm_strike
            ),
            None,
        )
        if probe is None:
            print(f"  {probe_type}: no monitored ATM contract")
            continue
        assessment = evaluate_contract(
            probe, quote_views.get(probe.instrument_key), exchange_now, option_settings
        )
        verdict = "PASS" if assessment.passed else "FAIL"
        print(
            f"  {probe.trading_symbol} [{probe.instrument_key}]: {verdict} "
            f"quality={assessment.quality} metrics={assessment.metrics}"
        )
        for reason in assessment.fail_reasons:
            print(f"    fail: {reason}")
        for reason in assessment.cautions[:2]:
            print(f"    caution: {reason}")
        if assessment.unavailable:
            print(f"    unavailable: {list(assessment.unavailable)}")
    selections_by_type = {}
    for selection in selections:
        selections_by_type.setdefault(selection.option_type, selection)
    scores_by_type = {}
    for scoring_direction in ("CE", "PE"):
        index_quote = collector.quote(index_key)
        scores_by_type[scoring_direction] = score_opportunity(
            config=scoring_settings,
            **build_scoring_contexts(
                scoring_direction, snapshot, regime, candidates,
                float(index_quote.ltp) if index_quote is not None and index_quote.ltp else None,
                assessment=assessments_by_type.get(scoring_direction),
                selection=selections_by_type.get(scoring_direction),
                strategy_settings=strategy_settings,
            ),
        )
    index_quote = collector.quote(index_key)
    required_allowed, required_blocking = data_gate({index_key: results[index_key]})
    risk_settings = risk_settings_from_config(config)
    decision = decide(
        RiskInputs(
            exchange_now=exchange_now,
            data_gate_allowed=required_allowed,
            data_gate_blocking=required_blocking,
            segment_statuses=collector.health_snapshot()["segment_statuses"],
            spot_ltp=(
                float(index_quote.ltp)
                if index_quote is not None and index_quote.ltp else None
            ),
            candidates=candidates,
            scores=scores_by_type,
            selections=selections_by_type,
            active_expiry=universe.expiry,
            assessments=assessments_by_type,
        ),
        InMemorySignalState(),
        risk_settings,
    )
    print("=== RISK / SIGNAL DECISION (internal state; alerts arrive in Phase 11) ===")
    print(f"decision: {decision.state}")
    print(f"gates: {decision.gates}")
    print(f"trades_today: {decision.trades_today}/{decision.max_daily_trades}")
    for line in decision.veto_reasons:
        print(f"  veto: {line}")
    for line in decision.wait_reasons:
        print(f"  wait: {line}")
    for line in decision.reasons:
        print(f"  note: {line}")
    if decision.plan is not None:
        print(f"  plan: {decision.plan}")
    print("(Decisions are computed in memory; nothing is persisted or sent.)")
    print("(Contract assessments are computed in memory and are not persisted.)")
    print("(Score results are computed in memory and are not persisted.)")
    print("(No candidate, rejected or otherwise, has been persisted.)")
    print("(No candle, quote, feature or regime data has been persisted anywhere.)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
