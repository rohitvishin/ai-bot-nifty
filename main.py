"""Application entry point.

Phase 0 scope:
- Startup validation of configuration (--check-config).
- Structured logging to console and a rotating file under LOG_DIR.
- Basic startup/shutdown flow with graceful termination on SIGINT/SIGTERM.
- No broker connection, market data handling or trading logic yet.
"""

from __future__ import annotations

import argparse
import copy
import datetime as dt
import logging
import logging.handlers
import os
import signal
import sys
import threading
from typing import Any, Callable, Mapping, Sequence
from zoneinfo import ZoneInfo

from broker import instruments
from broker.universe_manager import UniverseManager, UniverseRefresh
from broker.upstox_client import (
    UpstoxApiError,
    UpstoxAuthError,
    UpstoxClient,
    UpstoxRateLimitError,
)
from config import AppConfig, ConfigError, load_config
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
from options.option_evaluator import build_quote_views, option_settings_from_config
from data.operational_store import (
    ENTRY_METRIC_COLUMNS,
    OperationalStore,
    OpportunityDraft,
    RecordOutcome,
    StoreError,
    signal_id_for,
    validate_metrics,
)
from signals.entry_metrics import LatestValue, build_entry_metrics, five_minute_regime
from data.market_status import MarketStatusPoller
from notifications.dispatcher import DispatchSettings, NotificationDispatcher
from notifications.lifecycle import (
    STOP_FEED,
    STOP_SHUTDOWN,
    STOP_STARTUP_FAILED,
    STOP_UNEXPECTED,
    MarketStateWatcher,
    MarketView,
    StartedView,
    StoppedView,
    format_engine_started,
    format_engine_stopped,
    format_market_event,
    market_key,
    queue_notice,
    started_key,
    stopped_key,
)
from options.expiry import parse_clock
from notifications.message_formatter import (
    PlaceholderError,
    build_alert_view,
    format_alert,
)
from notifications.telegram_bot import TelegramClient
from risk.risk_manager import RiskInputs, decide, risk_settings_from_config
from signals.opportunity_context import build_opportunity_context
from signals.opportunity_monitor import OpportunityMonitor, monitor_settings_from_config
from signals.signal_manager import SqliteSignalState





APP_NAME = "nifty-signal-engine"
logger = logging.getLogger(APP_NAME)


def setup_logging(log_level: str, log_dir: str) -> None:
    """Configure structured application logging (console + rotating file)."""
    os.makedirs(log_dir, exist_ok=True)
    formatter = logging.Formatter(
        "%(asctime)s %(levelname)s %(name)s %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S%z",
    )

    root = logging.getLogger()
    root.setLevel(getattr(logging, log_level.upper(), logging.INFO))
    root.handlers.clear()

    console = logging.StreamHandler()
    console.setFormatter(formatter)
    root.addHandler(console)

    file_handler = logging.handlers.RotatingFileHandler(
        os.path.join(log_dir, f"{APP_NAME}.log"),
        maxBytes=5 * 1024 * 1024,
        backupCount=5,
    )
    file_handler.setFormatter(formatter)
    root.addHandler(file_handler)


LAST_STOP_SIGNAL: str | None = None


def _shutdown_requested(signum: int, frame: Any) -> None:
    global LAST_STOP_SIGNAL
    LAST_STOP_SIGNAL = signal.Signals(signum).name
    logger.info("Shutdown signal received (%s).", LAST_STOP_SIGNAL)
    raise SystemExit(0)


def check_config(env: Any = None) -> int:
    """Validate configuration only. Returns a process exit code."""
    try:
        config = load_config(env)
    except ConfigError as exc:
        print(f"Configuration check FAILED: {exc}", file=sys.stderr)
        return 2
    print("Configuration check OK.")
    for key, value in config.startup_summary().items():
        print(f"  {key}: {value}")
    print(
        "  secrets: UPSTOX_ACCESS_TOKEN, TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID "
        "are set but not displayed."
    )
    return 0


def _exchange_today(config: AppConfig) -> dt.date:
    """Current exchange-local date (separate from processing time)."""
    return dt.datetime.now(ZoneInfo(config.trading.timezone)).date()


def discover(config: AppConfig) -> int:
    """Phase 1 verification: auth check plus instrument mapping summary."""
    profile: dict | None = None
    try:
        client = UpstoxClient(config.upstox.access_token)
        try:
            profile = client.get_profile()
        except UpstoxAuthError as exc:
            # Some Upstox apps restrict account endpoints to registered static
            # IPs (UDAPI1221). Market-data endpoints are not restricted the
            # same way, so continue; an actually invalid token fails below.
            logger.warning("Profile endpoint unavailable: %s", exc)
        discovery_now = dt.datetime.now(ZoneInfo(config.trading.timezone))
        universe = instruments.discover_universe(
            client=client,
            index_name=config.monitoring.index_name,
            as_of=discovery_now.date(),
            strike_span=config.monitoring.strike_span,
            now=discovery_now,
            session_close=parse_clock(config.trading.market_close),
        )
    except UpstoxAuthError as exc:
        logger.error("Upstox authentication failed: %s", exc)
        print(f"Discovery FAILED (auth): {exc}", file=sys.stderr)
        return 3
    except UpstoxRateLimitError as exc:
        logger.error("Upstox rate limit hit: %s", exc)
        print(f"Discovery FAILED (rate limit): {exc}", file=sys.stderr)
        return 3
    except (UpstoxApiError, instruments.InstrumentResolutionError,
            instruments.InstrumentDataError) as exc:
        logger.error("Instrument discovery failed: %s", exc)
        print(f"Discovery FAILED: {exc}", file=sys.stderr)
        return 4

    summary = universe.summary()
    logger.info("Instrument discovery completed: %s", summary)
    if profile is not None:
        print("Upstox authentication OK "
              f"(broker={profile.get('broker')}, account_active={profile.get('is_active')}).")
    else:
        print("Upstox token accepted by market-data endpoints; the profile "
              "endpoint is restricted by the app's static-IP whitelist, so the "
              "account-level check was skipped.")
    print(f"Index instrument: {summary['index_key']} ({summary['index_symbol']})")
    print(f"Active option expiry: {summary['expiry']}")
    print(f"Strike interval: {summary['strike_interval']:g}")
    print(f"Lot size: {summary['lot_size']}")
    print(f"ATM strike (from live index LTP): {summary['atm_strike']:g}")
    print(
        "Monitoring universe: "
        f"{summary['monitored_strikes']} strikes around ATM -> "
        f"{summary['monitored_ce']} CE and {summary['monitored_pe']} PE contracts "
        f"({len(universe.monitoring_instrument_keys)} keys total)."
    )
    print(f"Contracts available at active expiry: {summary['contracts_at_expiry']}")
    if summary["malformed_rows_skipped"]:
        print(
            f"Malformed contract rows skipped (not guessed): "
            f"{summary['malformed_rows_skipped']}"
        )
    ce = universe.contracts_of_type("CE")
    sample = ", ".join(c.trading_symbol for c in ce[:3]) or "-"
    print(f"Sample CE symbols near ATM: {sample}")
    return 0


def _instrument_inputs(collector, builder, gap_window_minutes, exchange_now):
    quote = collector.quote(builder.instrument_key)
    return InstrumentInputs(
        quote_present=quote is not None,
        ltp_valid=bool(quote is not None and quote.ltp and quote.ltp > 0),
        last_update_age_seconds=collector.quote_age_seconds(
            builder.instrument_key
        ),
        completed_1m_candles=builder.completed_1m_count(),
        recent_gap_minutes=builder.recent_gap_count(
            gap_window_minutes, exchange_now
        ),
    )


def _lifecycle_counts(
    store: OperationalStore, config: AppConfig, now: dt.datetime
) -> tuple[int, int]:
    """(signals issued today, ACTIVE opportunities) for lifecycle messages."""
    return store.trades_today(now.date()), len(store.active_opportunities())


def _queue_started_notice(
    store, config, now, market_status, feed_state, trades_today, active, unclean
) -> None:
    try:
        text = format_engine_started(
            StartedView(
                at=now,
                segment=config.risk.required_segment,
                market_status=market_status,
                feed_state=feed_state,
                trades_today=trades_today,
                max_daily_trades=config.trading.max_daily_trades,
                resumed_opportunities=active,
                warmup_minutes=config.data_quality.warmup_minutes,
                previous_run_unclean=unclean,
            )
        )
        queue_notice(store, started_key(now), text, now)
    except Exception:
        logger.exception("Could not queue the engine-started notice")


def _queue_market_notice(store, config, transition, trades_today, active) -> None:
    try:
        text = format_market_event(
            MarketView(
                transition=transition,
                segment=config.risk.required_segment,
                trades_today=trades_today,
                max_daily_trades=config.trading.max_daily_trades,
                active_opportunities=active,
                opportunity_close_time=config.opportunity.close_time,
            )
        )
        if queue_notice(store, market_key(transition.event, transition.at), text, transition.at):
            logger.warning(
                "MARKET %s (%s -> %s)", transition.event,
                transition.previous_status, transition.status,
            )
    except Exception:
        logger.exception("Could not queue the market notice")


def _announce_stop_and_flush(
    store: OperationalStore,
    dispatcher: NotificationDispatcher,
    config: AppConfig,
    now: dt.datetime,
    stop_reason: tuple[str, str],
) -> None:
    """Record a clean stop, queue the 'engine stopped' notice and send it now.

    Runs after the worker threads have stopped, so nothing else is sending.
    Never raises: shutdown must always complete.
    """
    kind, detail = stop_reason
    try:
        store.record_data_quality_event(
            now, "ENGINE_STOPPED", "INFO" if kind == STOP_SHUTDOWN else "WARNING",
            f"engine stopped ({kind})",
        )
        if config.notify.lifecycle_notices:
            trades_today, active = _lifecycle_counts(store, config, now)
            text = format_engine_stopped(
                StoppedView(
                    at=now,
                    kind=kind,
                    detail=detail if kind != STOP_SHUTDOWN else "",
                    trades_today=trades_today,
                    max_daily_trades=config.trading.max_daily_trades,
                    active_opportunities=active,
                )
            )
            queue_notice(store, stopped_key(kind, now), text, now)
        results = dispatcher.flush()
        logger.info(
            "Final notification flush: %s",
            [(r.key, r.action) for r in results] or "nothing pending",
        )
    except Exception:
        logger.exception("Could not announce the engine stop")


HEARTBEAT_FILENAME = "heartbeat"
LOOP_INTERVAL_SECONDS = 5.0
EXIT_FEED_STOPPED = 6


def write_heartbeat(path: str) -> None:
    """Refresh the liveness file read by scripts/healthcheck.py."""
    try:
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(dt.datetime.now(dt.timezone.utc).isoformat())
    except OSError:
        logger.debug("Could not write heartbeat file %s", path)


# Outcome context is only taken live: an outcome recorded later than this
# (for example CLOSED_BY_TIME applied on the next start) gets NULL instead.
OUTCOME_CONTEXT_MAX_LAG_SECONDS = 60.0
# A 5m regime label is recomputed on every new 5m candle; older is stale.
FIVE_MINUTE_REGIME_MAX_AGE_SECONDS = 360.0


def compute_entry_metrics(
    decision: Any,
    candidates: Sequence[Any],
    candles_1m: Sequence[Any],
    price_features: Mapping[str, Any],
    session_open: str,
) -> dict[str, Any] | None:
    """Entry-quality metrics for a decision; None on any failure (never raises)."""
    try:
        candidate = next(
            (c for c in candidates if c.candidate_id == decision.setup_candidate_id),
            None,
        )
        plan = decision.plan
        if candidate is None or plan is None:
            return None

        def feature(name: str) -> float | None:
            result = price_features.get(name)
            return result.value if result is not None and result.available else None

        metrics = build_entry_metrics(
            direction=candidate.direction,
            signal_at=decision.decided_at,
            spot=plan.spot_at_decision,
            reference=candidate.reference_level,
            invalidation=plan.spot_invalidation,
            breakout_at=getattr(candidate, "breakout_at", None),
            retest_price=getattr(candidate, "retest_price", None),
            candles_1m=candles_1m,
            atr_value=feature("atr"),
            ema20_value=feature("ema20"),
            session_open=dt.time.fromisoformat(session_open),
        )
        return validate_metrics(metrics, ENTRY_METRIC_COLUMNS)
    except Exception:
        logger.exception(
            "Entry metrics for %s could not be computed; stored as NULL",
            getattr(decision, "idempotency_key", None),
        )
        return None


def _log_skipped_active(
    signal_id: str,
    decision: Any,
    active_id: str | None,
    skip_logged: set[tuple[str, str]] | None,
) -> None:
    """Log a signal skipped by the one-active-opportunity rule, once per pair.

    The decision stays actionable on every cycle while the lock holds, so the
    (skipped signal, active opportunity) pair is remembered to keep the log to
    a single line instead of one every few seconds.
    """
    pair = (signal_id, str(active_id))
    if skip_logged is not None:
        if pair in skip_logged:
            return
        skip_logged.add(pair)
    logger.info(
        "SIGNAL_SKIPPED_ACTIVE_OPPORTUNITY: skipped %s (%s %s) because "
        "opportunity %s is still ACTIVE; one opportunity at a time",
        signal_id, decision.state, decision.contract_symbol, active_id,
    )


def report_opportunity(
    decision: Any,
    store: OperationalStore,
    signal_state: SqliteSignalState,
    monitor: OpportunityMonitor,
    regime: Any,
    candidates: list,
    scores_by_type: dict,
    selections_by_type: dict,
    spot: float | None,
    blocked_alert_keys: set[str],
    skip_logged: set[tuple[str, str]] | None = None,
    entry_metrics: Callable[[], Mapping[str, Any] | None] | None = None,
) -> bool:
    """Build the alert, persist signal + ACTIVE opportunity + PENDING alert.

    Nothing is recorded unless a valid, placeholder-free alert message can be
    produced, so a stored opportunity always has a deliverable alert.
    """
    key = decision.idempotency_key
    if key in blocked_alert_keys:
        return False
    signal_id = signal_id_for(key)
    # One active opportunity at a time, across CE/PE and every strike. This
    # early read avoids building an alert that cannot be recorded; the
    # authoritative check repeats inside the recording transaction below.
    active_id = store.active_opportunity_id()
    if active_id is not None:
        _log_skipped_active(signal_id, decision, active_id, skip_logged)
        return False
    candidate = next(
        (c for c in candidates if c.candidate_id == decision.setup_candidate_id), None
    )
    score = scores_by_type.get(decision.option_type)
    selection = selections_by_type.get(decision.option_type)
    assessment = selection.selected if selection is not None else None
    if candidate is None or score is None or assessment is None:
        blocked_alert_keys.add(key)
        logger.error("Cannot build alert for %s: pipeline context missing", signal_id)
        return False
    trades_after = signal_state.trades_today(decision.trading_date) + 1
    try:
        text = format_alert(
            build_alert_view(
                signal_id, decision, regime.regime, candidate, score,
                assessment, spot, trades_after,
            )
        )
    except PlaceholderError as exc:
        blocked_alert_keys.add(key)
        logger.error(
            "Alert for %s blocked by message validation (%s); signal NOT recorded",
            signal_id, exc,
        )
        store.record_data_quality_event(
            decision.decided_at, "ALERT_BLOCKED", "ERROR",
            f"alert for {signal_id} failed message validation: {exc}",
        )
        return False
    context_values, excursion_seed = build_opportunity_context(
        decision, candidate, score, selection, spot
    )
    draft = OpportunityDraft(
        market_regime=regime.regime,
        score_breakdown={
            "normalized_score": round(score.normalized_score, 2),
            "coverage_percent": round(score.coverage_percent, 2),
            "signal_quality": round(score.normalized_score, 2),
            "data_confidence": round(score.coverage_percent, 2),
            "version": score.scoring_version,
            "components": {
                name: [round(c.earned, 2), round(c.maximum, 2), bool(c.available)]
                for name, c in score.component_scores.items()
            },
            "unavailable": list(score.unavailable_components),
        },
        alert_text=text,
        # Analysis only; evaluated here so skipped signals cost nothing.
        entry_metrics=entry_metrics() if entry_metrics is not None else None,
        context=context_values,
        excursion_seed=excursion_seed,
    )
    outcome, outcome_id = signal_state.record_signal_outcome(decision, draft)
    if outcome is RecordOutcome.ACTIVE_OPPORTUNITY_EXISTS:
        # Lost a race with another writer between the early read and the insert.
        _log_skipped_active(signal_id, decision, outcome_id, skip_logged)
        return False
    recorded = outcome is RecordOutcome.RECORDED
    if recorded:
        monitor.refresh()
        plan = decision.plan
        logger.warning(
            "OPPORTUNITY %s %s %s recorded ACTIVE: entry=%.2f target=%.2f stop=%.2f "
            "(Telegram alert queued; manual execution only)",
            signal_id, decision.state, decision.contract_symbol,
            plan.entry_reference_ask, plan.target_premium, plan.stop_loss_premium,
        )
    return recorded


def store_status(config: AppConfig) -> int:
    """Print operational-store health: schema, tables, counters, size."""
    try:
        store = OperationalStore(config.database_path)
    except StoreError as exc:
        print(f"Store check FAILED: {exc}", file=sys.stderr)
        return 5
    try:
        today = _exchange_today(config)
        print(f"database: {config.database_path}")
        print(f"schema_version: {store.schema_version()}")
        print(f"tables: {store.table_names()}")
        print(f"row_counts: {store.row_counts()}")
        print(f"trades_today: {store.trades_today(today)}/{config.trading.max_daily_trades}")
        print(f"pending_notifications: {len(store.pending_notifications())}")
        print(f"notification_counts: {store.notification_counts()}")
        print(f"opportunity_counts: {store.opportunity_counts()}")
        for row in store.active_opportunities():
            print(
                f"  ACTIVE {row['opportunity_id']} {row['direction']} "
                f"{row['trading_symbol']} entry={row['entry_reference']:g} "
                f"target={row['target_price']:g} stop={row['stop_loss_price']:g}"
            )
        print(f"size_bytes: {store.size_bytes()}")
        print(
            f"retention: events {config.store.event_retention_days}d, "
            f"signals {config.store.signal_retention_days}d"
        )
        print("(No market data is stored; operational records only.)")
    finally:
        store.close()
    return 0


def run(config: AppConfig) -> int:
    """Run the application.

    Phase 3: live collector feeding in-memory 1m candles (with derived
    5m/15m) and the data-quality gate. Analysis, scoring, risk and
    notifications remain future phases.
    """
    logger.info(
        "Starting %s (alert-only mode: collector, analysis pipeline, risk "
        "decision, operational store and Telegram alerts; no orders are "
        "ever placed).",
        APP_NAME,
    )
    for key, value in config.startup_summary().items():
        logger.info("Config %s=%s", key, value)

    stop = threading.Event()
    signal.signal(signal.SIGINT, _shutdown_requested)
    signal.signal(signal.SIGTERM, _shutdown_requested)
    collector_thread: threading.Thread | None = None
    dispatcher_thread: threading.Thread | None = None
    poller_thread: threading.Thread | None = None
    exit_code = 0
    stop_reason: tuple[str, str] | None = None

    collector: MarketDataCollector | None = None
    try:
        store = OperationalStore(config.database_path)
    except StoreError as exc:
        logger.error(
            "Operational store unavailable: %s. Refusing to run because "
            "signals require durable daily-limit state.", exc,
        )
        print(f"Startup aborted: {exc}", file=sys.stderr)
        return 5

    exchange_zone = ZoneInfo(config.trading.timezone)

    def exchange_clock() -> dt.datetime:
        return dt.datetime.now(exchange_zone)

    # Created before anything can fail so that even a startup failure (for
    # example an expired Upstox token) can still be reported on Telegram.
    dispatcher = NotificationDispatcher(
        store,
        TelegramClient(
            config.telegram.bot_token,
            config.telegram.chat_id,
            timeout=config.notify.request_timeout_seconds,
        ),
        DispatchSettings(
            send_enabled=config.notify.send_enabled,
            max_alert_age_seconds=config.notify.max_alert_age_seconds,
            max_attempts=config.notify.max_attempts,
            retry_base_seconds=config.notify.retry_base_seconds,
            retry_max_seconds=config.notify.retry_max_seconds,
        ),
        exchange_clock,
    )
    previous_run_unclean = store.latest_lifecycle_event() == "ENGINE_STARTED"
    store.record_data_quality_event(
        exchange_clock(), "ENGINE_STARTED", "INFO", "engine process started"
    )
    try:
        rest = UpstoxClient(config.upstox.access_token)
        session_close_time = parse_clock(config.trading.market_close)
        startup_now = exchange_clock()
        universe = instruments.discover_universe(
            client=rest,
            index_name=config.monitoring.index_name,
            as_of=startup_now.date(),
            strike_span=config.monitoring.strike_span,
            now=startup_now,
            session_close=session_close_time,
        )
        logger.info("Instrument universe: %s", universe.summary())
        logger.info(
            "Expiry selection at startup: date=%s time=%s active_expiry=%s "
            "available_expiries=%s skipped_expiries=%s",
            startup_now.date().isoformat(), startup_now.strftime("%H:%M:%S"),
            universe.expiry.isoformat(),
            [e.isoformat() for e in universe.available_expiries],
            {e.isoformat(): why for e, why in universe.skipped_expiries},
        )
        universe_manager = UniverseManager(
            universe,
            discover=lambda now: instruments.discover_universe(
                client=rest,
                index_name=config.monitoring.index_name,
                as_of=now.date(),
                strike_span=config.monitoring.strike_span,
                now=now,
                session_close=session_close_time,
            ),
        )
        keys = [universe.underlying_index.instrument_key] + universe.monitoring_instrument_keys
        metrics_index_key = universe.underlying_index.instrument_key
        five_minute_cache = LatestValue()

        def outcome_context(_opportunity: Any, outcome_at: dt.datetime) -> dict[str, Any]:
            """Live NIFTY context for an outcome (analysis only)."""
            now = exchange_clock()
            if abs((now - outcome_at).total_seconds()) > OUTCOME_CONTEXT_MAX_LAG_SECONDS:
                return {}
            context: dict[str, Any] = {
                "five_minute_regime": five_minute_cache.get(
                    now, FIVE_MINUTE_REGIME_MAX_AGE_SECONDS
                )
            }
            if collector is not None:
                quote = collector.quote(metrics_index_key)
                age = collector.quote_age_seconds(metrics_index_key)
                if (
                    quote is not None and quote.ltp
                    and age is not None and age <= config.feed.stale_after_seconds
                ):
                    context["underlying_price"] = float(quote.ltp)
            return context

        monitor = OpportunityMonitor(
            store,
            monitor_settings_from_config(config),
            exchange_clock,
            segment_provider=lambda: (
                collector.segment_status(config.risk.required_segment)
                if collector is not None else None
            ),
            outcome_context=outcome_context,
            underlying_key=universe.underlying_index.instrument_key,
            quote_lookup=lambda key: (
                collector.quote(key) if collector is not None else None
            ),
            age_lookup=lambda key: (
                collector.quote_age_seconds(key) if collector is not None else None
            ),
            candles_provider=lambda: builders[metrics_index_key].candles("1m"),
        )
        # Restart recovery: close opportunities left ACTIVE from earlier dates
        # or past the cutoff (needs no feed), then resume the rest.
        monitor.sweep(
            exchange_clock(), feed_connected=False,
            quote_lookup=lambda _key: None, age_lookup=lambda _key: None,
        )
        resumed = monitor.refresh()
        extra_keys = sorted(monitor.active_instrument_keys() - set(keys))
        logger.info(
            "Restart recovery: resuming %d ACTIVE opportunities "
            "(%d contract keys outside the current universe will be subscribed)",
            resumed, len(extra_keys),
        )
        collector_keys = keys + extra_keys
        collector = MarketDataCollector.live(
            rest_client=rest,
            instrument_keys=collector_keys,
            mode=config.feed.mode,
            stale_after_seconds=config.feed.stale_after_seconds,
            chunk_size=config.feed.chunk_size,
            reconnect_base_seconds=config.feed.reconnect_base_seconds,
            reconnect_max_attempts=config.feed.reconnect_max_attempts,
            timezone_name=config.trading.timezone,
            pause_window=config.feed.pause_window,
        )
        collector_thread = threading.Thread(
            target=collector.run, args=(stop,), name="feed-collector", daemon=True
        )
        collector.attach_observer(monitor.on_quote)
        collector_thread.start()
        logger.info(
            "Market-data collector started (%d instrument keys).", len(collector_keys)
        )
        market_poller = MarketStatusPoller(
            fetch=lambda: rest.get_exchange_status(config.market.status_exchange),
            apply=collector.note_market_statuses,
            segment=config.risk.required_segment,
            interval_seconds=config.market.poll_seconds,
        )
        poller_thread = threading.Thread(
            target=market_poller.run, args=(stop,), name="market-status", daemon=True
        )
        poller_thread.start()
        market_watcher = MarketStateWatcher()
        started_at = exchange_clock()
        startup_notice_sent = not config.notify.lifecycle_notices
        logger.info(
            "Market status polling started (exchange=%s -> segment=%s, every %gs)",
            config.market.status_exchange, config.risk.required_segment,
            config.market.poll_seconds,
        )
        dispatcher_thread = threading.Thread(
            target=dispatcher.run, args=(stop,), name="telegram-dispatcher", daemon=True
        )
        dispatcher_thread.start()
        blocked_alert_keys: set[str] = set()
        skip_logged: set[tuple[str, str]] = set()
        logger.info(
            "Notification dispatcher started (send_enabled=%s); pending messages "
            "from earlier runs resume automatically.", config.notify.send_enabled,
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
        index_key = universe.underlying_index.instrument_key
        option_keys = universe.monitoring_instrument_keys
        strategy_settings = strategy_settings_from_config(config)
        session_open_time = dt.time.fromisoformat(config.trading.market_open)
        seeds = HigherTimeframeSeeds()
        seeded_on: dt.date | None = None

        def seed_higher_timeframes(now: dt.datetime) -> None:
            """Fetch previous-session and today's completed 5m/15m candles."""
            for interval in (5, 15):
                try:
                    result = fetch_seed_candles(
                        rest, index_key, interval, now, config.trading.timezone,
                        config.trading.market_open, config.trading.market_close,
                        config.strategy.seed_lookback_days,
                    )
                except (UpstoxAuthError, UpstoxRateLimitError):
                    raise
                except Exception as exc:  # seeding must never stop the engine
                    logger.exception("Higher-timeframe seeding raised unexpectedly")
                    seeds.status[f"{interval}m"] = f"seeding error: {type(exc).__name__}"
                    continue
                if result.ok:
                    seeds.seed(
                        result.timeframe, result.candles, result.detail,
                        result.session_closes,
                    )
                    logger.info("Seeded %s: %s", result.timeframe, result.detail)
                else:
                    seeds.status[result.timeframe] = result.detail
                    logger.error(
                        "Higher-timeframe seeding failed (%s): %s. The %s context "
                        "stays INSUFFICIENT_DATA until enough live candles exist.",
                        result.timeframe, result.detail, result.timeframe,
                    )

        if config.strategy.seed_enabled:
            seed_higher_timeframes(exchange_clock())
            seeded_on = exchange_clock().date()
        else:
            logger.warning("Higher-timeframe seeding is disabled (HISTORY_SEED_ENABLED).")
        prior_option_quotes: dict[str, object] = {}
        last_prior_capture: dt.datetime | None = None
        regime_thresholds = thresholds_from_config(config)
        regime_classifier = MarketRegimeClassifier(regime_thresholds)
        last_five_minute_start: dt.datetime | None = None
        last_regime_label: str | None = None
        setup_engine = DirectionalSetupEngine(
            setup_thresholds_from_config(config)
        )
        last_candidate_ids: tuple[str, ...] = ()
        scoring_settings = scoring_settings_from_config(config)
        last_score_summary: tuple[str, ...] = ()
        last_review_state: tuple | None = None
        last_selection_atm: float | None = None
        last_expiry_status: tuple | None = None
        last_suspended_logged: tuple | None = None

        def apply_universe(refresh: UniverseRefresh) -> None:
            """Adopt a rebuilt universe: subscriptions, candle builders, state."""
            nonlocal universe, keys, option_keys, prior_option_quotes, last_selection_atm
            new = refresh.new
            new_index_key = new.underlying_index.instrument_key
            new_keys = [new_index_key] + new.monitoring_instrument_keys
            # Contracts of an ACTIVE opportunity stay subscribed whatever the expiry.
            protected = sorted(monitor.active_instrument_keys())
            desired = list(dict.fromkeys(new_keys + protected))
            added, removed = collector.update_instrument_keys(desired)
            for key in desired:
                if key not in builders:
                    builders[key] = CandleBuilder(
                        instrument_key=key,
                        timezone_name=config.trading.timezone,
                        session_open=config.trading.market_open,
                        session_close=config.trading.market_close,
                    )
            for key in [k for k in builders if k not in desired]:
                del builders[key]
            universe = new
            keys = new_keys
            option_keys = new.monitoring_instrument_keys
            prior_option_quotes = {}
            last_selection_atm = None
            store.record_data_quality_event(
                exchange_clock(), "OPTION_UNIVERSE_REBUILT", "INFO",
                f"expiry {refresh.old.expiry.isoformat()} -> {new.expiry.isoformat()} "
                f"({refresh.reason}); +{len(added)}/-{len(removed)} subscriptions",
            )
            logger.warning(
                "Subscriptions updated after universe rebuild: +%d / -%d keys, %d protected "
                "by active opportunities, %d total", len(added), len(removed),
                len(protected), len(desired),
            )
        last_review_at: dt.datetime | None = None
        option_settings = option_settings_from_config(config)
        last_selection_summary: tuple[str, ...] = ()
        risk_settings = risk_settings_from_config(config)
        signal_state = SqliteSignalState(store, config.trading.max_daily_trades)
        last_decision_summary: tuple[str, ...] = ()
        last_index_state: str | None = None
        last_connection_state: str | None = None
        last_cleanup: dt.datetime | None = None
        logger.info(
            "Operational store ready: trades_today=%d/%d (restored from disk)",
            store.trades_today(_exchange_today(config)),
            config.trading.max_daily_trades,
        )

        heartbeat_file = os.path.join(config.log_dir, HEARTBEAT_FILENAME)
        while not stop.is_set():
            stop.wait(timeout=LOOP_INTERVAL_SECONDS)
            if collector_thread is not None and not collector_thread.is_alive():
                # The feed gave up (reconnect attempts exhausted) or died.
                # Continuing would leave the engine running but deaf, so exit
                # non-zero and let the supervisor (Docker) restart it. The
                # heartbeat is deliberately NOT refreshed.
                logger.error(
                    "Market-data collector is no longer running "
                    "(reconnect attempts exhausted: %s); exiting with code %d "
                    "so the supervisor restarts the engine.",
                    collector.health_snapshot().get("reconnect_exhausted"),
                    EXIT_FEED_STOPPED,
                )
                store.record_data_quality_event(
                    dt.datetime.now(exchange_zone),
                    "FEED_COLLECTOR_STOPPED",
                    "ERROR",
                    "market-data collector stopped; engine exiting for restart",
                )
                exit_code = EXIT_FEED_STOPPED
                break
            write_heartbeat(heartbeat_file)
            exchange_now = dt.datetime.now(ZoneInfo(config.trading.timezone))
            refresh = universe_manager.maintain(exchange_now)
            if refresh is not None:
                apply_universe(refresh)
            universe = universe_manager.universe
            expiry_tradable = universe_manager.is_tradable(exchange_now)
            expiry_status = (exchange_now.date(), universe.expiry, expiry_tradable)
            if expiry_status != last_expiry_status:
                logger.info(
                    "Expiry status: date=%s active_expiry=%s universe_expiry=%s tradable=%s "
                    "available_expiries=%s",
                    exchange_now.date().isoformat(),
                    (universe.expected_expiry(exchange_now) or "none known"),
                    universe.expiry.isoformat(), expiry_tradable,
                    [e.isoformat() for e in universe.available_expiries],
                )
                last_expiry_status = expiry_status

            segment_status = collector.segment_status(config.risk.required_segment)
            transition = market_watcher.observe(segment_status, exchange_now)
            if config.notify.lifecycle_notices:
                trades_now, active_now = _lifecycle_counts(store, config, exchange_now)
                if transition is not None:
                    _queue_market_notice(
                        store, config, transition, trades_now, active_now
                    )
                if not startup_notice_sent and (
                    segment_status is not None
                    or (exchange_now - started_at).total_seconds() >= 30.0
                ):
                    _queue_started_notice(
                        store, config, exchange_now, segment_status,
                        collector.connection_state(), trades_now, active_now,
                        previous_run_unclean,
                    )
                    startup_notice_sent = True
            for target in builders.values():
                target.complete_as_of(exchange_now)
            if config.strategy.seed_enabled and seeded_on != exchange_now.date():
                try:
                    seed_higher_timeframes(exchange_now)
                except (UpstoxAuthError, UpstoxRateLimitError):
                    logger.exception("Daily higher-timeframe re-seed failed")
                seeded_on = exchange_now.date()
            monitor.sweep(
                exchange_now,
                feed_connected=collector.connection_state() == "CONNECTED",
                quote_lookup=collector.quote,
                age_lookup=collector.quote_age_seconds,
            )
            index_builder = builders[index_key]
            # Analysis only: refresh the 5m regime label on each new 5m candle.
            candles_5m = index_builder.candles("5m")
            latest_5m = candles_5m[-1].start if candles_5m else None
            if latest_5m != last_five_minute_start:
                try:
                    five_minute_cache.set(
                        five_minute_regime(candles_5m, regime_thresholds, exchange_now),
                        exchange_now,
                    )
                except Exception:
                    logger.exception("Five-minute regime could not be computed")
                last_five_minute_start = latest_5m
            results = {
                key: quality_monitor.evaluate(
                    key,
                    _instrument_inputs(
                        collector, builders[key],
                        config.data_quality.gap_window_minutes, exchange_now,
                    ),
                )
                for key in keys
            }
            allowed, blocking = data_gate(results)
            index_summary = index_builder.summary()
            snapshot = build_feature_snapshot(
                index_candles_1m=index_builder.candles("1m"),
                index_quote=collector.quote(index_key),
                option_contracts=universe.monitored_contracts,
                option_quotes_current={
                    key: collector.quote(key) for key in option_keys
                },
                option_quotes_prior=prior_option_quotes or None,
            )
            feature_summary = summarize_snapshot(snapshot)
            regime = regime_classifier.evaluate(
                RegimeInputs.from_parts(
                    closes=[c.close for c in index_builder.candles("1m")],
                    price_features=snapshot.price,
                    volatility_features=snapshot.volatility,
                )
            )
            if regime.regime != last_regime_label:
                logger.info(
                    "Regime transition -> %s (previous=%s, held=%s)",
                    regime.regime, regime.previous_regime,
                    regime.held_by_hysteresis,
                )
                for line in regime.evidence:
                    logger.info("Regime evidence: %s", line)
                last_regime_label = regime.regime
            completed_closes_series = index_builder.candles("1m")
            candidates = setup_engine.evaluate(
                completed_closes_series,
                chain_metrics=snapshot.chain,
                exchange_now=exchange_now,
            )
            candidate_ids = tuple(c.candidate_id for c in candidates)
            if candidate_ids != last_candidate_ids:
                logger.info(
                    "Active directional candidates: %d", len(candidates)
                )
                for candidate in candidates:
                    logger.info(
                        "Candidate %s: direction=%s type=%s reference=%s "
                        "entry_trigger=%s invalidation=%s expiry=%s",
                        candidate.candidate_id,
                        candidate.direction,
                        candidate.setup_type,
                        candidate.reference_level,
                        candidate.entry_trigger,
                        candidate.invalidation_level,
                        candidate.expiry.isoformat(),
                    )
                last_candidate_ids = candidate_ids
            index_quote = collector.quote(index_key)
            last_close = (
                float(index_quote.ltp)
                if index_quote is not None and index_quote.ltp
                else (
                    float(completed_closes_series[-1].close)
                    if completed_closes_series
                    else None
                )
            )
            quote_views = build_quote_views(
                option_keys,
                quote_lookup=collector.quote,
                age_lookup=collector.quote_age_seconds,
                prior_lookup=prior_option_quotes.get,
            )
            # Strikes are chosen around the LIVE ATM, not the one captured when the
            # universe was built (possibly hours and hundreds of points ago).
            selection_atm, atm_is_live = instruments.current_atm_strike(universe, last_close)
            if selection_atm != last_selection_atm:
                logger.info(
                    "Selection ATM %s (universe built at %s, spot %s, live=%s) "
                    "date=%s expiry=%s",
                    selection_atm, universe.atm_strike, last_close, atm_is_live,
                    exchange_now.date().isoformat(), universe.expiry.isoformat(),
                )
                note = instruments.coverage_note(
                    universe, selection_atm, option_settings.strike_offsets
                )
                if note:
                    logger.warning("Option coverage: %s", note)
                last_selection_atm = selection_atm
            selection_summaries: list[str] = []
            selections_by_type: dict[str, object] = {}
            if candidates and not expiry_tradable:
                suspended = (exchange_now.date(), universe.expiry)
                if suspended != last_suspended_logged:
                    logger.error(
                        "Option selection SUSPENDED: active expiry %s is not tradable at "
                        "%s and the universe could not be rebuilt yet (%s)",
                        universe.expiry.isoformat(), exchange_now.isoformat(timespec="seconds"),
                        universe_manager.last_error or "rebuild pending",
                    )
                    last_suspended_logged = suspended
            for candidate in (candidates if expiry_tradable else ()):
                selection = select_contract(
                    candidate=candidate,
                    contracts=universe.monitored_contracts,
                    atm_strike=selection_atm,
                    strike_interval=universe.strike_interval,
                    active_expiry=universe.expiry,
                    quote_views=quote_views,
                    exchange_now=exchange_now,
                    settings=option_settings,
                )
                chosen = (
                    selection.selected.trading_symbol
                    if selection.selected is not None
                    else "NONE"
                )
                selection_summaries.append(
                    f"{candidate.candidate_id}->{chosen}"
                )
                selections_by_type.setdefault(selection.option_type, selection)
            if tuple(selection_summaries) != last_selection_summary:
                for summary in selection_summaries:
                    logger.info("Contract selection %s", summary)
                last_selection_summary = tuple(selection_summaries)
            atr_result = snapshot.price["atr"]
            atr_value = float(atr_result.value) if atr_result.available else None
            ema20_result = snapshot.price["ema20"]
            ema20_value = float(ema20_result.value) if ema20_result.available else None
            today_1m = [c for c in completed_closes_series if c.start.date() == exchange_now.date()]
            market_context = build_market_context(
                seeds, candles_5m, index_builder.candles("15m"), today_1m,
                atr_value, exchange_now, strategy_settings, config.trading.market_open,
            )
            assessments_by_type: dict[str, object] = {}
            for candidate in candidates:
                option_type = "CE" if candidate.direction == "BULLISH" else "PE"
                if option_type in assessments_by_type:
                    continue
                try:
                    assessments_by_type[option_type] = assess_candidate(
                        option_type, candidate, market_context, last_close, atr_value,
                        ema20_value, today_1m, None, exchange_now, session_open_time,
                        strategy_settings,
                    )
                except Exception:
                    logger.exception("Strategy assessment failed for %s", candidate.candidate_id)
            score_summaries: list[str] = []
            scores_by_type: dict[str, object] = {}
            for scoring_direction in ("CE", "PE"):
                score = score_opportunity(
                    config=scoring_settings,
                    **build_scoring_contexts(
                        scoring_direction,
                        snapshot,
                        regime,
                        candidates,
                        last_close,
                        assessment=assessments_by_type.get(scoring_direction),
                        selection=selections_by_type.get(scoring_direction),
                        strategy_settings=strategy_settings,
                    ),
                )
                scores_by_type[scoring_direction] = score
                score_summaries.append(
                    f"{score.direction}:{score.normalized_score:.1f}/{score.band}"
                    f"/conf{score.coverage_percent:.0f}%"
                    f"/elig{'Y' if score.alert_eligible_by_score else 'N'}"
                    + (f"/missing={','.join(score.critical_missing)}" if score.critical_missing else "")
                )
            if tuple(score_summaries) != last_score_summary:
                for direction_summary in score_summaries:
                    logger.info("Opportunity score %s", direction_summary)
                last_score_summary = tuple(score_summaries)

            health_now = collector.health_snapshot()
            segment_statuses = health_now["segment_statuses"]
            index_state = results[index_key].state.value
            if index_state != last_index_state:
                store.record_data_quality_event(
                    exchange_now,
                    f"INDEX_{index_state}",
                    "INFO" if index_state == "HEALTHY" else "WARNING",
                    results[index_key].reasons[0],
                    instrument_key=index_key,
                )
                last_index_state = index_state
            connection_state = health_now["connection_state"]
            if connection_state != last_connection_state:
                store.record_data_quality_event(
                    exchange_now,
                    f"FEED_{connection_state}",
                    "INFO" if connection_state == "CONNECTED" else "WARNING",
                    f"feed connection state {connection_state}; "
                    f"reconnect attempts {health_now['stats']['reconnect_attempts']}",
                )
                last_connection_state = connection_state
            if (
                last_cleanup is None
                or (exchange_now - last_cleanup).total_seconds() >= 6 * 3600
            ):
                removed = store.cleanup(
                    exchange_now,
                    config.store.event_retention_days,
                    config.store.signal_retention_days,
                )
                logger.info("Operational store cleanup removed %s", removed)
                last_cleanup = exchange_now
            # Required for a signal: the NIFTY index series (all analysis uses
            # index candles). Option quote freshness is enforced per selected
            # contract by the evaluator; far-strike options that tick rarely
            # must not block every session.
            required_allowed, required_blocking = data_gate(
                {index_key: results[index_key]}
            )
            decision = decide(
                RiskInputs(
                    exchange_now=exchange_now,
                    data_gate_allowed=required_allowed,
                    data_gate_blocking=required_blocking,
                    segment_statuses=segment_statuses,
                    spot_ltp=last_close,
                    candidates=candidates,
                    scores=scores_by_type,
                    selections=selections_by_type,
                    active_expiry=universe.expiry,
                    assessments=assessments_by_type,
                ),
                signal_state,
                risk_settings,
            )
            decision_summary = (
                decision.state,
                "; ".join(decision.veto_reasons[:2] + decision.wait_reasons[:2]),
            )
            if decision_summary != last_decision_summary:
                logger.info(
                    "Decision %s | vetoes=%s | waits=%s",
                    decision.state,
                    list(decision.veto_reasons[:3]),
                    list(decision.wait_reasons[:3]),
                )
                last_decision_summary = decision_summary
            review_lines = []
            for review_type, review in assessments_by_type.items():
                review_score = scores_by_type.get(review_type)
                review_selection = selections_by_type.get(review_type)
                metrics = getattr(getattr(review_selection, "selected", None), "metrics", None) or {}
                review_lines.append(
                    f"{review.log_line()} regime={regime.regime} "
                    + (
                        f"quality={review_score.normalized_score:.1f}({review_score.band}) "
                        f"confidence={review_score.coverage_percent:.0f}% "
                        f"eligible_by_score={review_score.alert_eligible_by_score} "
                        if review_score is not None else ""
                    )
                    + f"expiry={universe.expiry.isoformat()} "
                    f"option_spread={metrics.get('spread_percent')} "
                    f"quote_age={metrics.get('quote_age_seconds')} "
                    f"contract={getattr(getattr(review_selection, 'selected', None), 'trading_symbol', 'NONE')} "
                    + (
                        "selection=[" + " | ".join(review_selection.reasons[:2])[:300] + "] "
                        if review_selection is not None and review_selection.selected is None else ""
                    )
                    + f"decision={decision.state}"
                    + (
                        f" required_move={decision.plan.required_underlying_move:.1f}"
                        f"({decision.plan.required_move_basis})"
                        if decision.plan is not None
                        and decision.plan.required_underlying_move is not None
                        and decision.option_type == review_type else ""
                    )
                )
            # Values tick constantly, so review lines are throttled: logged when the
            # decision state changes and otherwise at most every 30 seconds.
            review_state = (decision.state, tuple(sorted(assessments_by_type)))
            if review_lines and (
                review_state != last_review_state
                or last_review_at is None
                or (exchange_now - last_review_at).total_seconds() >= 30.0
            ):
                for line in review_lines:
                    logger.info("Candidate review %s", line)
                last_review_state, last_review_at = review_state, exchange_now
            if decision.actionable:
                report_opportunity(
                    decision=decision,
                    store=store,
                    signal_state=signal_state,
                    monitor=monitor,
                    regime=regime,
                    candidates=candidates,
                    scores_by_type=scores_by_type,
                    selections_by_type=selections_by_type,
                    spot=last_close,
                    blocked_alert_keys=blocked_alert_keys,
                    skip_logged=skip_logged,
                    entry_metrics=lambda: compute_entry_metrics(
                        decision, candidates, completed_closes_series,
                        snapshot.price, config.trading.market_open,
                    ),
                )
            logger.info(
                "Pipeline health: gate=%s index_state=%s candles_1m=%d "
                "forming=%s gaps=%d blocked_instruments=%d frames=%s "
                "ema20=%s rsi=%s pcr=%s regime=%s candidates=%d "
                "scores=[%s] chain_premium_coverage=%s",
                allowed,
                results[index_key].state.value,
                index_summary["completed_1m"],
                index_summary["forming"],
                index_summary["gap_minutes"],
                len(blocking),
                collector.health_snapshot()["stats"]["frames"],
                "yes" if snapshot.price["ema20"].available else "no",
                "yes" if snapshot.price["rsi"].available else "no",
                "yes" if snapshot.chain.pcr.available else "no",
                regime.regime,
                len(candidates),
                "; ".join(score_summaries),
                snapshot.chain.coverage["with_premium"],
            )
            if (
                last_prior_capture is None
                or (exchange_now - last_prior_capture).total_seconds() >= 60.0
            ):
                prior_option_quotes = {
                    key: copy.copy(collector.quote(key))
                    for key in option_keys
                    if collector.quote(key) is not None
                }
                last_prior_capture = exchange_now
    except (UpstoxAuthError, UpstoxRateLimitError) as exc:
        logger.error(
            "Startup failed (Upstox authentication/rate limit): %s. Renew "
            "UPSTOX_ACCESS_TOKEN in .env, then restart the application.", exc,
        )
        stop_reason = (
            STOP_STARTUP_FAILED,
            "Upstox rejected the access token or the request was rate-limited. "
            "Renew UPSTOX_ACCESS_TOKEN in .env.",
        )
        return 3
    except (
        UpstoxApiError,
        instruments.InstrumentResolutionError,
        instruments.InstrumentDataError,
    ) as exc:
        logger.error("Startup failed during instrument discovery: %s", exc)
        stop_reason = (
            STOP_STARTUP_FAILED,
            "Instrument discovery failed (see the engine log).",
        )
        return 4
    finally:
        active_error = sys.exc_info()[1]
        stop.set()
        if collector_thread is not None:
            collector_thread.join(timeout=15.0)
        if dispatcher_thread is not None:
            dispatcher_thread.join(timeout=15.0)
        if poller_thread is not None:
            poller_thread.join(timeout=5.0)
        if stop_reason is None:
            if exit_code == EXIT_FEED_STOPPED:
                stop_reason = (STOP_FEED, "")
            elif isinstance(active_error, (SystemExit, KeyboardInterrupt)):
                stop_reason = (STOP_SHUTDOWN, LAST_STOP_SIGNAL or "")
            elif active_error is not None:
                stop_reason = (STOP_UNEXPECTED, type(active_error).__name__)
            else:
                stop_reason = (STOP_SHUTDOWN, "")
        _announce_stop_and_flush(
            store, dispatcher, config, exchange_clock(), stop_reason
        )
        store.close()
        logger.info("Shutdown complete.")

    return exit_code



def main(argv: list[str] | None = None, env: dict | None = None) -> int:
    parser = argparse.ArgumentParser(prog=APP_NAME)
    parser.add_argument(
        "--check-config",
        action="store_true",
        help="Validate configuration and exit without starting the engine.",
    )
    parser.add_argument(
        "--store-status",
        action="store_true",
        help="Print operational-store schema, tables, counters and size, then exit.",
    )
    parser.add_argument(
        "--discover",
        action="store_true",
        help="Verify Upstox authentication and print the NIFTY instrument "
        "mapping and ATM monitoring universe, then exit.",
    )
    args = parser.parse_args(argv)

    # Logging bootstrap before config validation uses safe defaults; the real
    # level/directory are applied once configuration loads successfully.
    try:
        config = load_config(env)
    except ConfigError as exc:
        print(f"Startup aborted: {exc}", file=sys.stderr)
        return 2

    setup_logging(config.log_level, config.log_dir)

    if args.check_config:
        return check_config()
    if args.discover:
        return discover(config)
    if args.store_status:
        return store_status(config)

    return run(config)


if __name__ == "__main__":
    sys.exit(main())
