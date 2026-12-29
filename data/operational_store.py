"""SQLite operational persistence (Phase 10) - repository layer.

STORAGE POLICY (guide rules 3-6, section 7): this is NOT a market-data
store. It holds only:
  signals, signal_events, notification_events, daily_state,
  data_quality_events.
Ticks, candles, option-chain snapshots, feature vectors, score history and
rejected candidates are never written, and no method here accepts them.
All SQL lives in this module; strategy/risk code only calls methods.

Guarantees:
- Recording a signal is ONE transaction: duplicate check by idempotency key,
  daily-limit check, signal insert, daily counter increment and the CREATED
  event. A restart therefore cannot reset the limit and duplicate processing
  cannot create a second signal.
- Notification rows are keyed by a unique idempotency key; a DELIVERED row is
  never regressed, so retries cannot cause duplicate messages once delivery
  was recorded, and undelivered rows can be recovered after a restart.
- Free text is length-limited and redacted (bot tokens, bearer tokens);
  event details are restricted to a small whitelist of operational keys.
- Schema is versioned via PRAGMA user_version; a database from a newer
  version is refused, and a file backup is taken before any migration of an
  existing database.
"""

from __future__ import annotations

import contextlib
import dataclasses
import datetime as dt
import enum
import hashlib
import json
import math
import os
import re
import shutil
import sqlite3
import threading
import typing

SCHEMA_VERSION = 7

ALLOWED_TABLES = frozenset(
    {
        "signals",
        "signal_events",
        "notification_events",
        "daily_state",
        "data_quality_events",
        "opportunities",  # Phase 11: Telegram-reported opportunity tracking
        "opportunity_metrics",  # entry-quality instrumentation (analysis only)
        "opportunity_context",  # strategy context, exit rules and option quality
        "opportunity_excursions",  # MAE/MFE of underlying and premium
        "vx_signals",  # every detected VX setup and what became of it (schema v6)
        "manual_executions",  # optional log of trades the user executed by hand (schema v6)
        "m1_setups",  # every M1-CONF setup and its lifecycle status (schema v7)
        "m1_cooldowns",  # per-direction M1-CONF cooldown, started by ALERTED signals (schema v7)
        "m1_engine_state",  # last candle the M1-CONF engine evaluated (schema v7)
        "sqlite_sequence",  # SQLite's own AUTOINCREMENT bookkeeping
    }
)

OPPORTUNITY_ACTIVE = "ACTIVE"
OPPORTUNITY_TARGET_HIT = "TARGET_HIT"
OPPORTUNITY_STOP_LOSS_HIT = "STOP_LOSS_HIT"
OPPORTUNITY_CLOSED_BY_TIME = "CLOSED_BY_TIME"
OPPORTUNITY_MANUAL_REVIEW = "MANUAL_REVIEW"
TERMINAL_OPPORTUNITY_STATUSES = frozenset(
    {
        OPPORTUNITY_TARGET_HIT,
        OPPORTUNITY_STOP_LOSS_HIT,
        OPPORTUNITY_CLOSED_BY_TIME,
        OPPORTUNITY_MANUAL_REVIEW,
    }
)
MESSAGE_TEXT_LIMIT = 4096
DIAGNOSTICS_LIMIT = 4000
SCORE_BREAKDOWN_LIMIT = 3000

ALLOWED_DETAIL_KEYS = frozenset(
    {"from_status", "to_status", "reason", "note", "channel", "attempt", "delivery"}
)

SEVERITIES = ("INFO", "WARNING", "ERROR")
_TEXT_LIMIT = 200
_SUMMARY_LIMIT = 300

_REDACTIONS = (
    (re.compile(r"bot\d+:[A-Za-z0-9_\-]+"), "bot<redacted>"),
    (re.compile(r"(?i)bearer\s+[A-Za-z0-9._\-]+"), "Bearer <redacted>"),
    (re.compile(r"(?i)(token|secret|password)=([^\s&]+)"), r"\1=<redacted>"),
)

_SCHEMA_V1 = (
    """
    CREATE TABLE signals (
        id TEXT PRIMARY KEY,
        idempotency_key TEXT NOT NULL UNIQUE,
        created_at TEXT NOT NULL,
        trading_date TEXT NOT NULL,
        direction TEXT NOT NULL CHECK (direction IN ('BULLISH','BEARISH')),
        setup_type TEXT NOT NULL,
        instrument_key TEXT NOT NULL,
        option_symbol TEXT NOT NULL,
        expiry TEXT NOT NULL,
        strike REAL NOT NULL,
        option_type TEXT NOT NULL CHECK (option_type IN ('CE','PE')),
        opportunity_score REAL NOT NULL,
        score_band TEXT NOT NULL,
        score_coverage REAL NOT NULL,
        entry_reference REAL NOT NULL,
        invalidation_reference REAL NOT NULL,
        exit_plan TEXT NOT NULL,
        status TEXT NOT NULL CHECK (status IN ('ACTIVE','CLOSED'))
    )
    """,
    "CREATE INDEX idx_signals_trading_date ON signals (trading_date)",
    "CREATE INDEX idx_signals_instrument_status ON signals (instrument_key, status)",
    """
    CREATE TABLE signal_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        signal_id TEXT NOT NULL REFERENCES signals (id) ON DELETE CASCADE,
        event_type TEXT NOT NULL,
        event_at TEXT NOT NULL,
        details_json TEXT NOT NULL DEFAULT '{}'
    )
    """,
    "CREATE INDEX idx_signal_events_signal ON signal_events (signal_id)",
    """
    CREATE TABLE notification_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        signal_id TEXT NOT NULL REFERENCES signals (id) ON DELETE CASCADE,
        channel TEXT NOT NULL,
        idempotency_key TEXT NOT NULL UNIQUE,
        status TEXT NOT NULL CHECK (status IN ('PENDING','DELIVERED','FAILED')),
        attempt_count INTEGER NOT NULL DEFAULT 0,
        last_attempt_at TEXT,
        delivered_at TEXT,
        error_summary TEXT
    )
    """,
    """
    CREATE TABLE daily_state (
        trading_date TEXT PRIMARY KEY,
        actual_trade_count INTEGER NOT NULL CHECK (actual_trade_count >= 0),
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE data_quality_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        event_at TEXT NOT NULL,
        instrument_key TEXT,
        event_type TEXT NOT NULL,
        severity TEXT NOT NULL CHECK (severity IN ('INFO','WARNING','ERROR')),
        summary TEXT NOT NULL
    )
    """,
    "CREATE INDEX idx_dq_events_event_at ON data_quality_events (event_at)",
)

_SCHEMA_V2 = (
    # Rebuild notification_events: add message_text (so retries resend the
    # exact stored alert after a restart) and an ABANDONED status.
    "ALTER TABLE notification_events RENAME TO notification_events_v1",
    """
    CREATE TABLE notification_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        signal_id TEXT NOT NULL REFERENCES signals (id) ON DELETE CASCADE,
        channel TEXT NOT NULL,
        idempotency_key TEXT NOT NULL UNIQUE,
        status TEXT NOT NULL
            CHECK (status IN ('PENDING','DELIVERED','FAILED','ABANDONED')),
        attempt_count INTEGER NOT NULL DEFAULT 0,
        last_attempt_at TEXT,
        delivered_at TEXT,
        error_summary TEXT,
        message_text TEXT
    )
    """,
    "INSERT INTO notification_events (id, signal_id, channel, idempotency_key, "
    "status, attempt_count, last_attempt_at, delivered_at, error_summary) "
    "SELECT id, signal_id, channel, idempotency_key, status, attempt_count, "
    "last_attempt_at, delivered_at, error_summary FROM notification_events_v1",
    "DROP TABLE notification_events_v1",
    """
    CREATE TABLE opportunities (
        opportunity_id TEXT PRIMARY KEY REFERENCES signals (id) ON DELETE CASCADE,
        signal_timestamp TEXT NOT NULL,
        trading_date TEXT NOT NULL,
        direction TEXT NOT NULL CHECK (direction IN ('BUY_CE','BUY_PE')),
        trading_symbol TEXT NOT NULL,
        instrument_key TEXT NOT NULL,
        strike REAL NOT NULL,
        expiry TEXT NOT NULL,
        entry_reference REAL NOT NULL,
        target_price REAL NOT NULL,
        stop_loss_price REAL NOT NULL,
        opportunity_score REAL NOT NULL,
        score_breakdown_json TEXT NOT NULL,
        market_regime TEXT NOT NULL,
        setup_type TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'ACTIVE' CHECK (status IN
            ('ACTIVE','TARGET_HIT','STOP_LOSS_HIT','CLOSED_BY_TIME','MANUAL_REVIEW')),
        outcome_at TEXT,
        observed_premium REAL,
        outcome_detail TEXT,
        CHECK (stop_loss_price > 0 AND stop_loss_price < entry_reference
               AND entry_reference < target_price),
        CHECK ((status = 'ACTIVE' AND outcome_at IS NULL)
               OR (status != 'ACTIVE' AND outcome_at IS NOT NULL))
    )
    """,
    "CREATE INDEX idx_opportunities_status ON opportunities (status)",
    "CREATE INDEX idx_opportunities_instrument ON opportunities (instrument_key, status)",
    # The alert terms are permanent once reported.
    """
    CREATE TRIGGER opportunities_terms_immutable
    BEFORE UPDATE ON opportunities
    WHEN OLD.entry_reference != NEW.entry_reference
      OR OLD.target_price != NEW.target_price
      OR OLD.stop_loss_price != NEW.stop_loss_price
      OR OLD.signal_timestamp != NEW.signal_timestamp
      OR OLD.trading_symbol != NEW.trading_symbol
      OR OLD.instrument_key != NEW.instrument_key
      OR OLD.direction != NEW.direction
      OR OLD.strike != NEW.strike
      OR OLD.expiry != NEW.expiry
    BEGIN
        SELECT RAISE(ABORT, 'opportunity terms are immutable');
    END
    """,
    # A terminal status can never be overwritten.
    """
    CREATE TRIGGER opportunities_terminal_is_final
    BEFORE UPDATE ON opportunities
    WHEN OLD.status != 'ACTIVE'
    BEGIN
        SELECT RAISE(ABORT, 'terminal opportunity status cannot be overwritten');
    END
    """,
)

_SCHEMA_V3 = (
    # Lifecycle notices (engine start/stop, market open/close) are not tied to
    # a signal: signal_id becomes nullable, and created_at lets the dispatcher
    # refuse to send a stale notice late.
    "ALTER TABLE notification_events RENAME TO notification_events_v2",
    """
    CREATE TABLE notification_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        signal_id TEXT REFERENCES signals (id) ON DELETE CASCADE,
        channel TEXT NOT NULL,
        idempotency_key TEXT NOT NULL UNIQUE,
        status TEXT NOT NULL
            CHECK (status IN ('PENDING','DELIVERED','FAILED','ABANDONED')),
        attempt_count INTEGER NOT NULL DEFAULT 0,
        last_attempt_at TEXT,
        delivered_at TEXT,
        error_summary TEXT,
        message_text TEXT,
        created_at TEXT
    )
    """,
    "INSERT INTO notification_events (id, signal_id, channel, idempotency_key, "
    "status, attempt_count, last_attempt_at, delivered_at, error_summary, "
    "message_text) SELECT id, signal_id, channel, idempotency_key, status, "
    "attempt_count, last_attempt_at, delivered_at, error_summary, message_text "
    "FROM notification_events_v2",
    "DROP TABLE notification_events_v2",
)

_SCHEMA_V4 = (
    # Entry-quality instrumentation: one row per opportunity, analysis only.
    # A separate table because outcome metrics are written when the
    # opportunity becomes terminal, and the opportunities_terminal_is_final
    # trigger (rightly) refuses any later update to that row. Opportunities
    # recorded before this version simply have no row: their metrics are NULL.
    """
    CREATE TABLE opportunity_metrics (
        opportunity_id TEXT PRIMARY KEY
            REFERENCES opportunities (opportunity_id) ON DELETE CASCADE,
        metrics_version INTEGER,
        created_at TEXT NOT NULL,
        leg_start_time TEXT,
        leg_start_price REAL,
        leg_direction TEXT,
        spot_at_signal REAL,
        leg_move_points REAL,
        leg_move_atr REAL,
        ema20_distance_points REAL,
        ema20_distance_atr REAL,
        breakout_reference REAL,
        retest_price REAL,
        breakout_to_signal_seconds REAL,
        breakout_extension_points REAL,
        underlying_risk_points REAL,
        atr_at_signal REAL,
        ema20_at_signal REAL,
        previous_opportunity_id TEXT,
        previous_opportunity_status TEXT,
        seconds_since_previous_outcome REAL,
        same_direction_as_previous INTEGER,
        same_market_leg INTEGER,
        outcome_recorded_at TEXT,
        outcome_duration_seconds REAL,
        completed_candles_before_outcome INTEGER,
        underlying_price_at_outcome REAL,
        breakout_level_reclaimed INTEGER,
        five_minute_market_regime TEXT
    )
    """,
)
_SCHEMA_V5 = (
    # Additive migration: existing rows and ids are untouched, new columns are
    # NULL for older opportunities. The alert terms stay immutable.
    "ALTER TABLE opportunities ADD COLUMN exit_reason TEXT",
    "ALTER TABLE opportunities ADD COLUMN exit_price_basis TEXT",
    "ALTER TABLE opportunities ADD COLUMN scoring_version TEXT",
    """
    CREATE TABLE opportunity_context (
        opportunity_id TEXT PRIMARY KEY
            REFERENCES opportunities (opportunity_id) ON DELETE CASCADE,
        created_at TEXT NOT NULL,
        scoring_version TEXT,
        signal_quality REAL,
        data_confidence REAL,
        entry_spot REAL,
        entry_atr REAL,
        exit_invalidation_level REAL,
        exit_reference_level REAL,
        breakout_at TEXT,
        previous_close REAL,
        previous_high REAL,
        previous_low REAL,
        open_price REAL,
        gap_points REAL,
        gap_percent REAL,
        opening_range_high REAL,
        opening_range_low REAL,
        higher_timeframe_regime TEXT,
        mtf_alignment TEXT,
        setup_class TEXT,
        leg_maturity TEXT,
        leg_pace TEXT,
        leg_duration_minutes REAL,
        leg_candle_count INTEGER,
        exhaustion_flag INTEGER,
        room_points REAL,
        room_ratio REAL,
        room_level_price REAL,
        room_open INTEGER,
        required_underlying_move REAL,
        required_move_basis TEXT,
        breakout_class TEXT,
        breakout_body_atr REAL,
        days_to_expiry INTEGER,
        option_bid REAL,
        option_ask REAL,
        option_spread_percent REAL,
        option_quote_age_seconds REAL,
        option_bid_qty INTEGER,
        option_ask_qty INTEGER,
        option_volume INTEGER,
        option_oi REAL,
        option_delta REAL,
        option_gamma REAL,
        option_iv REAL,
        new_structure_formed INTEGER,
        diagnostics_json TEXT
    )
    """,
    """
    CREATE TABLE opportunity_excursions (
        opportunity_id TEXT PRIMARY KEY
            REFERENCES opportunities (opportunity_id) ON DELETE CASCADE,
        updated_at TEXT NOT NULL,
        entry_underlying REAL,
        entry_premium REAL,
        premium_basis TEXT,
        underlying_mfe REAL,
        underlying_mfe_at TEXT,
        underlying_mae REAL,
        underlying_mae_at TEXT,
        premium_mfe REAL,
        premium_mfe_at TEXT,
        premium_mae REAL,
        premium_mae_at TEXT,
        observations INTEGER NOT NULL DEFAULT 0
    )
    """,
)
_SCHEMA_V6 = (
    # Additive migration for the VX strategy: existing rows, ids, constraints and
    # triggers are untouched; the new column is NULL for every earlier opportunity.
    "ALTER TABLE opportunities ADD COLUMN strategy TEXT",
    """
    CREATE TABLE vx_signals (
        vx_signal_id TEXT PRIMARY KEY,
        strategy TEXT NOT NULL DEFAULT 'VX',
        trading_date TEXT NOT NULL,
        detected_at TEXT NOT NULL,
        module TEXT NOT NULL CHECK (module IN ('CONTINUE','REJECT')),
        direction TEXT NOT NULL CHECK (direction IN ('BULLISH','BEARISH')),
        expansion_direction TEXT NOT NULL CHECK (expansion_direction IN ('BULLISH','BEARISH')),
        expansion_start TEXT NOT NULL,
        expansion_open REAL NOT NULL,
        expansion_high REAL NOT NULL,
        expansion_low REAL NOT NULL,
        expansion_close REAL NOT NULL,
        confirmation_start TEXT NOT NULL,
        confirmation_open REAL NOT NULL,
        confirmation_high REAL NOT NULL,
        confirmation_low REAL NOT NULL,
        confirmation_close REAL NOT NULL,
        atr REAL NOT NULL,
        mean_prior_range REAL NOT NULL,
        stop_level REAL NOT NULL,
        disposition TEXT NOT NULL DEFAULT 'DETECTED' CHECK (disposition IN
            ('DETECTED','ALERTED','VALIDATION_REJECTED','RISK_BLOCKED',
             'SKIPPED_ACTIVE','EXPIRED')),
        disposition_at TEXT NOT NULL,
        disposition_reason TEXT,
        opportunity_id TEXT REFERENCES opportunities (opportunity_id)
    )
    """,
    "CREATE INDEX idx_vx_signals_date ON vx_signals (trading_date, disposition)",
    """
    CREATE TABLE manual_executions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        opportunity_id TEXT NOT NULL REFERENCES opportunities (opportunity_id),
        action TEXT NOT NULL CHECK (action IN ('ENTRY','EXIT')),
        executed_at TEXT NOT NULL,
        price REAL NOT NULL CHECK (price > 0),
        quantity INTEGER CHECK (quantity IS NULL OR quantity > 0),
        note TEXT,
        recorded_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX idx_manual_exec_opportunity ON manual_executions (opportunity_id)",
)
M1_STATUSES = (
    "ARMED", "CANCELLED", "EXPIRED", "ALERTED", "VALIDATION_REJECTED", "RISK_BLOCKED",
    "SKIPPED_ACTIVE",
)
# Statuses a CONFIRMED setup can end in after its alert decision.
M1_DECISION_STATUSES = frozenset({"VALIDATION_REJECTED", "RISK_BLOCKED", "SKIPPED_ACTIVE"})
_SCHEMA_V7 = (
    # Additive migration for M1-CONF: no existing table, row, constraint or trigger is
    # touched. A confirmed setup keeps status ARMED (with its confirmation columns set)
    # until the alert decision moves it to ALERTED, VALIDATION_REJECTED, RISK_BLOCKED or
    # SKIPPED_ACTIVE; a decision status is impossible without a confirmation.
    """
    CREATE TABLE m1_setups (
        setup_id TEXT PRIMARY KEY,
        strategy TEXT NOT NULL DEFAULT 'M1-CONF',
        trading_date TEXT NOT NULL,
        direction TEXT NOT NULL CHECK (direction IN ('BULLISH','BEARISH')),
        setup_start TEXT NOT NULL,
        setup_open REAL NOT NULL,
        setup_high REAL NOT NULL,
        setup_low REAL NOT NULL,
        setup_close REAL NOT NULL,
        ema20 REAL NOT NULL,
        setup_atr REAL NOT NULL CHECK (setup_atr > 0),
        session_bar INTEGER NOT NULL,
        armed_at TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'ARMED' CHECK (status IN
            ('ARMED','CANCELLED','EXPIRED','ALERTED','VALIDATION_REJECTED',
             'RISK_BLOCKED','SKIPPED_ACTIVE')),
        status_at TEXT NOT NULL,
        status_reason TEXT,
        resolved_bar_start TEXT,
        confirmation_start TEXT,
        confirmation_open REAL,
        confirmation_high REAL,
        confirmation_low REAL,
        confirmation_close REAL,
        confirmation_atr REAL,
        entry_reference REAL,
        raw_stop REAL,
        stop_level REAL,
        signal_time TEXT,
        confirmed_at TEXT,
        opportunity_id TEXT REFERENCES opportunities (opportunity_id),
        CHECK (status IN ('ARMED','CANCELLED','EXPIRED') OR confirmation_start IS NOT NULL),
        CHECK (status <> 'ALERTED' OR opportunity_id IS NOT NULL)
    )
    """,
    "CREATE INDEX idx_m1_setups_status ON m1_setups (status, trading_date)",
    """
    CREATE TABLE m1_cooldowns (
        direction TEXT PRIMARY KEY CHECK (direction IN ('BULLISH','BEARISH')),
        last_signal_start TEXT NOT NULL,
        setup_id TEXT NOT NULL REFERENCES m1_setups (setup_id),
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE m1_engine_state (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        last_evaluated TEXT,
        updated_at TEXT NOT NULL
    )
    """,
)
_MIGRATIONS: dict[int, tuple[str, ...]] = {
    1: _SCHEMA_V1, 2: _SCHEMA_V2, 3: _SCHEMA_V3, 4: _SCHEMA_V4, 5: _SCHEMA_V5,
    6: _SCHEMA_V6, 7: _SCHEMA_V7,
}
# Columns callers may supply. Re-entry context and bookkeeping columns are
# computed by the store itself and cannot be passed in.
ENTRY_METRIC_COLUMNS = frozenset({
    "metrics_version",
    "leg_start_time", "leg_start_price", "leg_direction", "spot_at_signal",
    "leg_move_points", "leg_move_atr", "ema20_distance_points", "ema20_distance_atr",
    "breakout_reference", "retest_price", "breakout_to_signal_seconds",
    "breakout_extension_points", "underlying_risk_points", "atr_at_signal",
    "ema20_at_signal",
})
OUTCOME_METRIC_COLUMNS = frozenset({
    "outcome_duration_seconds", "completed_candles_before_outcome",
    "underlying_price_at_outcome", "breakout_level_reclaimed",
    "five_minute_market_regime",
})
_METRIC_TEXT_COLUMNS = frozenset({
    "leg_start_time", "leg_direction", "five_minute_market_regime",
    "scoring_version", "breakout_at", "higher_timeframe_regime", "mtf_alignment",
    "setup_class", "leg_maturity", "leg_pace", "required_move_basis",
    "breakout_class", "diagnostics_json", "premium_basis",
    "underlying_mfe_at", "underlying_mae_at", "premium_mfe_at", "premium_mae_at",
    "updated_at",
})

# Strategy context stored with each opportunity (analysis and exit rules).
CONTEXT_COLUMNS = frozenset({
    "scoring_version", "signal_quality", "data_confidence", "entry_spot",
    "entry_atr", "exit_invalidation_level", "exit_reference_level", "breakout_at",
    "previous_close", "previous_high", "previous_low", "open_price", "gap_points",
    "gap_percent", "opening_range_high", "opening_range_low",
    "higher_timeframe_regime", "mtf_alignment", "setup_class", "leg_maturity",
    "leg_pace", "leg_duration_minutes", "leg_candle_count", "exhaustion_flag",
    "room_points", "room_ratio", "room_level_price", "room_open",
    "required_underlying_move", "required_move_basis", "breakout_class",
    "breakout_body_atr", "days_to_expiry", "option_bid", "option_ask",
    "option_spread_percent", "option_quote_age_seconds", "option_bid_qty",
    "option_ask_qty", "option_volume", "option_oi", "option_delta",
    "option_gamma", "option_iv", "diagnostics_json",
})
EXCURSION_COLUMNS = frozenset({
    "entry_underlying", "entry_premium", "premium_basis",
    "underlying_mfe", "underlying_mfe_at", "underlying_mae", "underlying_mae_at",
    "premium_mfe", "premium_mfe_at", "premium_mae", "premium_mae_at",
    "observations",
})


def validate_metrics(
    values: typing.Mapping[str, typing.Any] | None, allowed: frozenset[str]
) -> dict[str, typing.Any]:
    """Check a metrics mapping: known columns, finite scalars, short text.

    None is kept as NULL (a value that could not be measured is never
    estimated). Booleans are stored as 0/1.
    """
    clean: dict[str, typing.Any] = {}
    for key, value in (values or {}).items():
        if key not in allowed:
            raise StoreError(f"unknown metrics column {key!r}")
        if value is None:
            clean[key] = None
        elif key == "diagnostics_json":
            if not isinstance(value, str):
                raise StoreError(f"metric {key!r} must be text")
            # A JSON blob is stored whole or not at all: truncation would corrupt it.
            clean[key] = redact(value) if len(value) <= DIAGNOSTICS_LIMIT else None
        elif key in _METRIC_TEXT_COLUMNS:
            if not isinstance(value, str):
                raise StoreError(f"metric {key!r} must be text")
            clean[key] = clean_text(value, 60)
        elif isinstance(value, bool):
            clean[key] = int(value)
        elif isinstance(value, (int, float)):
            if not math.isfinite(float(value)):
                raise StoreError(f"metric {key!r} must be a finite number")
            clean[key] = value
        else:
            raise StoreError(f"metric {key!r} must be a number, boolean, text or None")
    return clean

LIFECYCLE_EVENT_TYPES = ("ENGINE_STARTED", "ENGINE_STOPPED")


class StoreError(Exception):
    """The operational store is unavailable, invalid or was misused."""


class RecordOutcome(enum.Enum):
    RECORDED = "RECORDED"
    DUPLICATE = "DUPLICATE"
    LIMIT_REACHED = "LIMIT_REACHED"
    # Another opportunity is still ACTIVE; only one may be open at a time.
    ACTIVE_OPPORTUNITY_EXISTS = "ACTIVE_OPPORTUNITY_EXISTS"


def signal_id_for(idempotency_key: str) -> str:
    """Deterministic signal id so retries and restarts map to one signal."""
    return "SIG-" + hashlib.sha256(idempotency_key.encode("utf-8")).hexdigest()[:12].upper()


def redact(text: str) -> str:
    for pattern, replacement in _REDACTIONS:
        text = pattern.sub(replacement, text)
    return text


def clean_text(value: typing.Any, limit: int = _TEXT_LIMIT) -> str:
    """Single-line, redacted, length-limited operational text."""
    return redact(" ".join(str(value).split()))[:limit]


def clean_message(value: str) -> str:
    """Multi-line message body: redacted and bounded, newlines preserved."""
    text = redact(str(value).strip())
    if not text:
        raise StoreError("message text must not be empty")
    if len(text) > MESSAGE_TEXT_LIMIT:
        raise StoreError(f"message text exceeds {MESSAGE_TEXT_LIMIT} characters")
    return text


@dataclasses.dataclass(frozen=True)
class OpportunityDraft:
    """Extra facts persisted with an actionable signal (Phase 11).

    `alert_text` is the exact Telegram message; storing it lets delivery
    retries and restarts resend identical content without rebuilding it.
    """

    market_regime: str
    score_breakdown: typing.Mapping[str, typing.Any]
    alert_text: str
    # Analysis-only entry-quality values (see ENTRY_METRIC_COLUMNS); None or
    # missing keys are stored as NULL. They never affect the signal itself.
    entry_metrics: typing.Mapping[str, typing.Any] | None = None
    # Strategy context, exit rules and option-quote facts (see CONTEXT_COLUMNS)
    # and the initial MAE/MFE baseline (see EXCURSION_COLUMNS).
    context: typing.Mapping[str, typing.Any] | None = None
    excursion_seed: typing.Mapping[str, typing.Any] | None = None
    # Strategy name stored on the opportunity (NULL for opportunities created before
    # schema v6) and, for VX, the detected setup this alert resolves (marked ALERTED
    # in the same transaction).
    strategy: str | None = None
    vx_signal_id: str | None = None
    # M1-CONF: the confirmed setup this alert resolves. In the same transaction it is
    # marked ALERTED and its direction's cooldown starts (owner decision P3).
    m1_setup_id: str | None = None


def _validate_details(details: typing.Mapping[str, typing.Any] | None) -> str:
    if not details:
        return "{}"
    clean: dict[str, typing.Any] = {}
    for key, value in details.items():
        if key not in ALLOWED_DETAIL_KEYS:
            raise StoreError(
                f"event detail key {key!r} is not an approved operational field"
            )
        if isinstance(value, str):
            clean[key] = clean_text(value)
        elif value is None or isinstance(value, (bool, int, float)):
            clean[key] = value
        else:
            raise StoreError(
                f"event detail {key!r} must be a short scalar, not {type(value).__name__}"
            )
    return json.dumps(clean, sort_keys=True)


class OperationalStore:
    def __init__(self, path: str):
        self._path = path
        self._lock = threading.RLock()
        try:
            if path != ":memory:":
                parent = os.path.dirname(os.path.abspath(path))
                os.makedirs(parent, exist_ok=True)
            self._conn = sqlite3.connect(
                path, check_same_thread=False, isolation_level=None, timeout=10.0
            )
            self._conn.row_factory = sqlite3.Row
            self._conn.execute("PRAGMA foreign_keys = ON")
            if path != ":memory:":
                self._conn.execute("PRAGMA journal_mode = WAL")
            self._conn.execute("PRAGMA synchronous = FULL")
            self._initialize_schema()
        except (sqlite3.Error, OSError) as exc:
            raise StoreError(f"cannot open operational store {path!r}: {exc}") from exc

    # ------------------------------------------------------------ lifecycle
    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except sqlite3.Error:
                pass

    @contextlib.contextmanager
    def _tx(self) -> typing.Iterator[sqlite3.Connection]:
        with self._lock:
            try:
                self._conn.execute("BEGIN IMMEDIATE")
            except sqlite3.Error as exc:
                raise StoreError(f"cannot begin transaction: {exc}") from exc
            try:
                yield self._conn
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            else:
                self._conn.execute("COMMIT")

    def _initialize_schema(self) -> None:
        current = int(self._conn.execute("PRAGMA user_version").fetchone()[0])
        if current > SCHEMA_VERSION:
            raise StoreError(
                f"database schema version {current} is newer than this "
                f"application supports ({SCHEMA_VERSION}); refusing to open"
            )
        if current == SCHEMA_VERSION:
            return
        if current > 0 and self._path != ":memory:":
            # Fold the WAL into the main file first so the copy is complete.
            self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            shutil.copyfile(self._path, f"{self._path}.bak-v{current}")
        for version in range(current + 1, SCHEMA_VERSION + 1):
            with self._tx() as conn:
                for statement in _MIGRATIONS[version]:
                    conn.execute(statement)
                conn.execute(f"PRAGMA user_version = {int(version)}")

    # ------------------------------------------------------------ inspection
    def schema_version(self) -> int:
        with self._lock:
            return int(self._conn.execute("PRAGMA user_version").fetchone()[0])

    def table_names(self) -> list[str]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
            ).fetchall()
        return [row["name"] for row in rows]

    def column_names(self, table: str) -> list[str]:
        if table not in ALLOWED_TABLES:
            raise StoreError(f"unknown table {table!r}")
        with self._lock:
            rows = self._conn.execute(f"PRAGMA table_info({table})").fetchall()
        return [row["name"] for row in rows]

    def row_counts(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        with self._lock:
            for table in sorted(ALLOWED_TABLES - {"sqlite_sequence"}):
                counts[table] = int(
                    self._conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                )
        return counts

    def size_bytes(self) -> int | None:
        if self._path == ":memory:" or not os.path.exists(self._path):
            return None
        return os.path.getsize(self._path)

    # --------------------------------------------------------- daily state
    def trades_today(self, trading_date: dt.date) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT actual_trade_count FROM daily_state WHERE trading_date = ?",
                (trading_date.isoformat(),),
            ).fetchone()
        return int(row[0]) if row else 0

    # ------------------------------------------------------------- signals
    def is_duplicate(self, idempotency_key: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM signals WHERE idempotency_key = ?", (idempotency_key,)
            ).fetchone()
        return row is not None

    def active_opportunity_id(self) -> str | None:
        """Id of the oldest ACTIVE opportunity, or None when none is open.

        Backs the one-active-opportunity rule. It reads SQLite every time, so
        the answer survives restarts and is shared by every connection.
        """
        with self._lock:
            row = self._conn.execute(
                "SELECT opportunity_id FROM opportunities WHERE status = 'ACTIVE' "
                "ORDER BY signal_timestamp, opportunity_id LIMIT 1"
            ).fetchone()
        return str(row[0]) if row else None

    def active_entry_reference(self, instrument_key: str) -> float | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT entry_reference FROM signals WHERE instrument_key = ? "
                "AND status = 'ACTIVE' ORDER BY created_at DESC, id DESC LIMIT 1",
                (instrument_key,),
            ).fetchone()
        return float(row[0]) if row else None

    def record_signal(
        self,
        decision: typing.Any,
        max_daily_trades: int,
        opportunity: OpportunityDraft | None = None,
    ) -> tuple[RecordOutcome, str | None]:
        """Atomically persist an actionable signal and advance the counter.

        With an `opportunity` draft the SAME transaction also stores the
        ACTIVE opportunity (original entry/target/stop-loss) and the PENDING
        Telegram alert row, so a reported opportunity can never exist
        without its record and a record can never exist without its alert.

        One opportunity at a time: when an `opportunity` draft is given and
        another opportunity is still ACTIVE, nothing is written and the result
        is (ACTIVE_OPPORTUNITY_EXISTS, <id of the active opportunity>). The
        check runs inside the same BEGIN IMMEDIATE transaction as the insert,
        so two simultaneous signals cannot both be accepted. The lock is
        released when the opportunity reaches any terminal status.
        """
        plan = getattr(decision, "plan", None)
        key = getattr(decision, "idempotency_key", None)
        if not getattr(decision, "actionable", False) or plan is None or not key:
            raise StoreError(
                "only actionable decisions with a plan and idempotency key "
                "can be recorded"
            )
        summary = getattr(decision, "score_summary", None) or {}
        for required in ("normalized_score", "band", "coverage_percent"):
            if required not in summary:
                raise StoreError(f"score summary lacks {required!r}")
        signal_id = signal_id_for(key)
        trading_date = decision.trading_date.isoformat()
        created_at = decision.decided_at.isoformat()
        direction = "BULLISH" if plan.option_type == "CE" else "BEARISH"
        breakdown_json = alert_text = None
        if opportunity is not None:
            for field_name in ("target_premium", "stop_loss_premium"):
                if getattr(plan, field_name, None) is None:
                    raise StoreError(f"plan lacks {field_name}; cannot record opportunity")
            breakdown_json = json.dumps(
                opportunity.score_breakdown, sort_keys=True, separators=(",", ":")
            )
            if len(breakdown_json) > SCORE_BREAKDOWN_LIMIT:
                raise StoreError("score breakdown exceeds the allowed size")
            if not clean_text(opportunity.market_regime):
                raise StoreError("opportunity requires a market regime")
            alert_text = clean_message(opportunity.alert_text)
            entry_metrics = validate_metrics(
                opportunity.entry_metrics, ENTRY_METRIC_COLUMNS
            )
            context_values = validate_metrics(opportunity.context, CONTEXT_COLUMNS)
            excursion_values = validate_metrics(
                opportunity.excursion_seed, EXCURSION_COLUMNS
            )
        try:
            with self._tx() as conn:
                if conn.execute(
                    "SELECT 1 FROM signals WHERE idempotency_key = ?", (key,)
                ).fetchone():
                    return RecordOutcome.DUPLICATE, signal_id
                row = conn.execute(
                    "SELECT actual_trade_count FROM daily_state WHERE trading_date = ?",
                    (trading_date,),
                ).fetchone()
                if (int(row[0]) if row else 0) >= max_daily_trades:
                    return RecordOutcome.LIMIT_REACHED, None
                if opportunity is not None:
                    active = conn.execute(
                        "SELECT opportunity_id FROM opportunities "
                        "WHERE status = 'ACTIVE' "
                        "ORDER BY signal_timestamp, opportunity_id LIMIT 1"
                    ).fetchone()
                    if active is not None:
                        return RecordOutcome.ACTIVE_OPPORTUNITY_EXISTS, str(active[0])
                conn.execute(
                    "INSERT INTO signals (id, idempotency_key, created_at, "
                    "trading_date, direction, setup_type, instrument_key, "
                    "option_symbol, expiry, strike, option_type, "
                    "opportunity_score, score_band, score_coverage, "
                    "entry_reference, invalidation_reference, exit_plan, status) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'ACTIVE')",
                    (
                        signal_id, key, created_at, trading_date, direction,
                        clean_text(decision.setup_type or "UNKNOWN"),
                        plan.instrument_key,
                        clean_text(plan.trading_symbol),
                        plan.expiry.isoformat(), float(plan.strike),
                        plan.option_type,
                        float(summary["normalized_score"]),
                        clean_text(summary["band"]),
                        float(summary["coverage_percent"]),
                        float(plan.entry_reference_ask),
                        float(plan.spot_invalidation),
                        clean_text(plan.exit_logic, 500),
                    ),
                )
                conn.execute(
                    "INSERT INTO daily_state (trading_date, actual_trade_count, "
                    "updated_at) VALUES (?, 1, ?) ON CONFLICT(trading_date) DO "
                    "UPDATE SET actual_trade_count = actual_trade_count + 1, "
                    "updated_at = excluded.updated_at",
                    (trading_date, created_at),
                )
                conn.execute(
                    "INSERT INTO signal_events (signal_id, event_type, event_at, "
                    "details_json) VALUES (?, 'CREATED', ?, ?)",
                    (signal_id, created_at, _validate_details({"to_status": "ACTIVE"})),
                )
                if opportunity is not None:
                    conn.execute(
                        "INSERT INTO opportunities (opportunity_id, signal_timestamp, "
                        "trading_date, direction, trading_symbol, instrument_key, "
                        "strike, expiry, entry_reference, target_price, "
                        "stop_loss_price, opportunity_score, score_breakdown_json, "
                        "market_regime, setup_type, status, scoring_version, strategy) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'ACTIVE',?,?)",
                        (
                            signal_id, created_at, trading_date,
                            f"BUY_{plan.option_type}",
                            clean_text(plan.trading_symbol), plan.instrument_key,
                            float(plan.strike), plan.expiry.isoformat(),
                            float(plan.entry_reference_ask),
                            float(plan.target_premium),
                            float(plan.stop_loss_premium),
                            float(summary["normalized_score"]),
                            breakdown_json,
                            clean_text(opportunity.market_regime),
                            clean_text(decision.setup_type or "UNKNOWN"),
                            clean_text(str(summary.get("scoring_version") or ""), 20) or None,
                            clean_text(opportunity.strategy, 20) if opportunity.strategy else None,
                        ),
                    )
                    if opportunity.vx_signal_id:
                        conn.execute(
                            "UPDATE vx_signals SET disposition = 'ALERTED', "
                            "disposition_at = ?, disposition_reason = ?, opportunity_id = ? "
                            "WHERE vx_signal_id = ? AND disposition = 'DETECTED'",
                            (created_at, "alert recorded and queued for Telegram",
                             signal_id, opportunity.vx_signal_id),
                        )
                    if opportunity.m1_setup_id:
                        self._alert_m1_setup(conn, opportunity.m1_setup_id, signal_id, created_at)
                    conn.execute(
                        "INSERT INTO notification_events (signal_id, channel, "
                        "idempotency_key, status, attempt_count, message_text, "
                        "created_at) VALUES (?, 'telegram', ?, 'PENDING', 0, ?, ?)",
                        (signal_id, f"alert:{signal_id}", alert_text, created_at),
                    )
                    self._insert_entry_metrics(
                        conn, signal_id, trading_date, created_at,
                        f"BUY_{plan.option_type}", entry_metrics,
                    )
                    self._insert_context(
                        conn, signal_id, trading_date, created_at, context_values,
                        excursion_values,
                    )
        except sqlite3.IntegrityError as exc:
            # Only a lost race on the unique signal key is a duplicate. Any
            # other constraint failure (e.g. target/stop ordering) is a real
            # error and must never be mistaken for a harmless duplicate.
            if "signals.idempotency_key" in str(exc) or "signals.id" in str(exc):
                return RecordOutcome.DUPLICATE, signal_id
            raise StoreError(f"could not record signal: {exc}") from exc
        except sqlite3.Error as exc:
            raise StoreError(f"could not record signal: {exc}") from exc
        return RecordOutcome.RECORDED, signal_id

    def close_signal(
        self,
        instrument_key: str,
        closed_at: dt.datetime,
        reason: str = "closed",
    ) -> int:
        """Close ACTIVE signals on an instrument; returns how many closed."""
        closed = 0
        with self._tx() as conn:
            rows = conn.execute(
                "SELECT id FROM signals WHERE instrument_key = ? AND status = 'ACTIVE'",
                (instrument_key,),
            ).fetchall()
            for row in rows:
                conn.execute("UPDATE signals SET status = 'CLOSED' WHERE id = ?", (row["id"],))
                conn.execute(
                    "INSERT INTO signal_events (signal_id, event_type, event_at, "
                    "details_json) VALUES (?, 'CLOSED', ?, ?)",
                    (
                        row["id"], closed_at.isoformat(),
                        _validate_details(
                            {"from_status": "ACTIVE", "to_status": "CLOSED",
                             "reason": reason}
                        ),
                    ),
                )
                closed += 1
        return closed

    def get_signal(self, signal_id: str) -> dict[str, typing.Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM signals WHERE id = ?", (signal_id,)
            ).fetchone()
        return dict(row) if row else None

    def signals_for_date(self, trading_date: dt.date) -> list[dict[str, typing.Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM signals WHERE trading_date = ? ORDER BY created_at, id",
                (trading_date.isoformat(),),
            ).fetchall()
        return [dict(row) for row in rows]

    def signal_events(self, signal_id: str) -> list[dict[str, typing.Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM signal_events WHERE signal_id = ? ORDER BY id",
                (signal_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def add_signal_event(
        self,
        signal_id: str,
        event_type: str,
        event_at: dt.datetime,
        details: typing.Mapping[str, typing.Any] | None = None,
    ) -> None:
        payload = _validate_details(details)
        with self._tx() as conn:
            if not conn.execute(
                "SELECT 1 FROM signals WHERE id = ?", (signal_id,)
            ).fetchone():
                raise StoreError(f"unknown signal {signal_id!r}")
            conn.execute(
                "INSERT INTO signal_events (signal_id, event_type, event_at, "
                "details_json) VALUES (?, ?, ?, ?)",
                (signal_id, clean_text(event_type, 50), event_at.isoformat(), payload),
            )

    # ------------------------------------------------------- notifications
    def ensure_notification(
        self,
        signal_id: str,
        channel: str,
        idempotency_key: str,
        message_text: str | None = None,
    ) -> dict[str, typing.Any]:
        """Create the delivery row once; repeated calls return the same row."""
        body = clean_message(message_text) if message_text is not None else None
        with self._tx() as conn:
            if not conn.execute(
                "SELECT 1 FROM signals WHERE id = ?", (signal_id,)
            ).fetchone():
                raise StoreError(f"unknown signal {signal_id!r}")
            conn.execute(
                "INSERT OR IGNORE INTO notification_events (signal_id, channel, "
                "idempotency_key, status, attempt_count, message_text) "
                "VALUES (?, ?, ?, 'PENDING', 0, ?)",
                (signal_id, clean_text(channel, 50), idempotency_key, body),
            )
            row = conn.execute(
                "SELECT * FROM notification_events WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
        return dict(row)

    def record_notification_attempt(
        self,
        idempotency_key: str,
        success: bool,
        attempted_at: dt.datetime,
        error_summary: str | None = None,
    ) -> dict[str, typing.Any]:
        """Record one delivery attempt; a DELIVERED row is never regressed."""
        with self._tx() as conn:
            row = conn.execute(
                "SELECT * FROM notification_events WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
            if row is None:
                raise StoreError(f"unknown notification {idempotency_key!r}")
            if row["status"] == "DELIVERED":
                return dict(row)
            stamp = attempted_at.isoformat()
            if success:
                conn.execute(
                    "UPDATE notification_events SET status='DELIVERED', "
                    "attempt_count = attempt_count + 1, last_attempt_at = ?, "
                    "delivered_at = ?, error_summary = NULL WHERE id = ?",
                    (stamp, stamp, row["id"]),
                )
            else:
                conn.execute(
                    "UPDATE notification_events SET status='FAILED', "
                    "attempt_count = attempt_count + 1, last_attempt_at = ?, "
                    "error_summary = ? WHERE id = ?",
                    (stamp, clean_text(error_summary or "unknown error"), row["id"]),
                )
            updated = conn.execute(
                "SELECT * FROM notification_events WHERE id = ?", (row["id"],)
            ).fetchone()
        return dict(updated)

    def pending_notifications(self) -> list[dict[str, typing.Any]]:
        """Rows still awaiting delivery (PENDING or FAILED, not ABANDONED)."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM notification_events WHERE status IN "
                "('PENDING','FAILED') ORDER BY id"
            ).fetchall()
        return [dict(row) for row in rows]

    def enqueue_system_notice(
        self, idempotency_key: str, message_text: str, at: dt.datetime
    ) -> bool:
        """Queue a lifecycle notice (no signal). False if the key already exists."""
        if not idempotency_key.startswith("system:"):
            raise StoreError("system notice keys must start with 'system:'")
        body = clean_message(message_text)
        with self._tx() as conn:
            cursor = conn.execute(
                "INSERT OR IGNORE INTO notification_events (signal_id, channel, "
                "idempotency_key, status, attempt_count, message_text, created_at) "
                "VALUES (NULL, 'telegram', ?, 'PENDING', 0, ?, ?)",
                (idempotency_key, body, at.isoformat()),
            )
            return cursor.rowcount == 1

    def latest_lifecycle_event(self) -> str | None:
        """Most recent ENGINE_STARTED / ENGINE_STOPPED event type, if any."""
        marks = ",".join("?" for _ in LIFECYCLE_EVENT_TYPES)
        with self._lock:
            row = self._conn.execute(
                f"SELECT event_type FROM data_quality_events WHERE event_type IN "
                f"({marks}) ORDER BY id DESC LIMIT 1",
                LIFECYCLE_EVENT_TYPES,
            ).fetchone()
        return row["event_type"] if row else None

    def get_notification(self, idempotency_key: str) -> dict[str, typing.Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM notification_events WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
        return dict(row) if row else None

    def abandon_notification(
        self, idempotency_key: str, reason: str, at: dt.datetime
    ) -> bool:
        """Stop retrying a notification; a DELIVERED row is never changed."""
        with self._tx() as conn:
            cursor = conn.execute(
                "UPDATE notification_events SET status = 'ABANDONED', "
                "error_summary = ?, last_attempt_at = ? WHERE idempotency_key = ? "
                "AND status IN ('PENDING','FAILED')",
                (clean_text(reason), at.isoformat(), idempotency_key),
            )
            return cursor.rowcount == 1

    def notification_counts(self) -> dict[str, int]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT status, COUNT(*) AS n FROM notification_events GROUP BY status"
            ).fetchall()
        counts = {"PENDING": 0, "DELIVERED": 0, "FAILED": 0, "ABANDONED": 0}
        counts.update({row["status"]: int(row["n"]) for row in rows})
        return counts

    # ------------------------------------------------------- opportunities
    def get_opportunity(self, opportunity_id: str) -> dict[str, typing.Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM opportunities WHERE opportunity_id = ?",
                (opportunity_id,),
            ).fetchone()
        return dict(row) if row else None

    def active_opportunities(self) -> list[dict[str, typing.Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM opportunities WHERE status = 'ACTIVE' "
                "ORDER BY signal_timestamp, opportunity_id"
            ).fetchall()
        return [dict(row) for row in rows]

    def list_opportunities(
        self, status: str | None = None, limit: int = 20
    ) -> list[dict[str, typing.Any]]:
        query = "SELECT * FROM opportunities"
        params: list[typing.Any] = []
        if status is not None:
            query += " WHERE status = ?"
            params.append(status)
        query += " ORDER BY signal_timestamp DESC, opportunity_id LIMIT ?"
        params.append(int(limit))
        with self._lock:
            rows = self._conn.execute(query, params).fetchall()
        return [dict(row) for row in rows]

    def opportunity_counts(self) -> dict[str, int]:
        """Basic operational report: totals per status (no analytics)."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT status, COUNT(*) AS n FROM opportunities GROUP BY status"
            ).fetchall()
        by_status = {row["status"]: int(row["n"]) for row in rows}
        return {
            "total": sum(by_status.values()),
            "active": by_status.get(OPPORTUNITY_ACTIVE, 0),
            "target_hit": by_status.get(OPPORTUNITY_TARGET_HIT, 0),
            "stop_loss_hit": by_status.get(OPPORTUNITY_STOP_LOSS_HIT, 0),
            "closed_by_time": by_status.get(OPPORTUNITY_CLOSED_BY_TIME, 0),
            "manual_review": by_status.get(OPPORTUNITY_MANUAL_REVIEW, 0),
        }

    def get_opportunity_metrics(
        self, opportunity_id: str
    ) -> dict[str, typing.Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM opportunity_metrics WHERE opportunity_id = ?",
                (opportunity_id,),
            ).fetchone()
        return dict(row) if row else None

    @staticmethod
    def _insert_entry_metrics(
        conn: sqlite3.Connection,
        opportunity_id: str,
        trading_date: str,
        created_at: str,
        buy_direction: str,
        entry: typing.Mapping[str, typing.Any],
    ) -> None:
        """Entry metrics plus re-entry context, inside the recording transaction.

        The previous opportunity is the most recent earlier one on the same
        trading date. All re-entry fields are NULL when there is none.
        """
        previous = conn.execute(
            "SELECT o.opportunity_id, o.status, o.outcome_at, o.direction, "
            "m.leg_start_time, m.leg_direction FROM opportunities o "
            "LEFT JOIN opportunity_metrics m ON m.opportunity_id = o.opportunity_id "
            "WHERE o.trading_date = ? AND o.opportunity_id != ? "
            "AND o.signal_timestamp <= ? "
            "ORDER BY o.signal_timestamp DESC, o.opportunity_id DESC LIMIT 1",
            (trading_date, opportunity_id, created_at),
        ).fetchone()
        reentry: dict[str, typing.Any] = {
            "previous_opportunity_id": None,
            "previous_opportunity_status": None,
            "seconds_since_previous_outcome": None,
            "same_direction_as_previous": None,
            "same_market_leg": None,
        }
        if previous is not None:
            reentry["previous_opportunity_id"] = previous["opportunity_id"]
            reentry["previous_opportunity_status"] = previous["status"]
            if previous["outcome_at"]:
                reentry["seconds_since_previous_outcome"] = round(
                    (
                        dt.datetime.fromisoformat(created_at)
                        - dt.datetime.fromisoformat(previous["outcome_at"])
                    ).total_seconds(),
                    3,
                )
            same_direction = previous["direction"] == buy_direction
            reentry["same_direction_as_previous"] = int(same_direction)
            if entry.get("leg_start_time") and previous["leg_start_time"]:
                reentry["same_market_leg"] = int(
                    same_direction
                    and entry.get("leg_direction") == previous["leg_direction"]
                    and entry["leg_start_time"] == previous["leg_start_time"]
                )
        values = {**entry, **reentry}
        columns = ["opportunity_id", "created_at", *values]
        conn.execute(
            f"INSERT INTO opportunity_metrics ({', '.join(columns)}) "
            f"VALUES ({', '.join('?' for _ in columns)})",
            (opportunity_id, created_at, *values.values()),
        )

    @staticmethod
    def _upsert_outcome_metrics(
        conn: sqlite3.Connection,
        opportunity_id: str,
        stamp: str,
        metrics: typing.Mapping[str, typing.Any],
    ) -> None:
        """Outcome metrics; creates the row for pre-instrumentation opportunities."""
        values = {"outcome_recorded_at": stamp, **metrics}
        columns = ["opportunity_id", "created_at", *values]
        updates = ", ".join(f"{name} = excluded.{name}" for name in values)
        conn.execute(
            f"INSERT INTO opportunity_metrics ({', '.join(columns)}) "
            f"VALUES ({', '.join('?' for _ in columns)}) "
            f"ON CONFLICT(opportunity_id) DO UPDATE SET {updates}",
            (opportunity_id, stamp, *values.values()),
        )

    @staticmethod
    def _insert_context(
        conn: sqlite3.Connection,
        opportunity_id: str,
        trading_date: str,
        created_at: str,
        context: typing.Mapping[str, typing.Any],
        excursion: typing.Mapping[str, typing.Any],
    ) -> None:
        """Context and excursion baseline, inside the recording transaction.

        `new_structure_formed` is derived here: 1 when this setup's breakout
        candle closed after the previous opportunity of the day was alerted
        (a genuinely new structure), 0 when it belongs to the structure the
        previous alert already used, NULL when there is no previous
        opportunity or the breakout time is unknown.
        """
        values = dict(context)
        previous = conn.execute(
            "SELECT signal_timestamp FROM opportunities "
            "WHERE trading_date = ? AND opportunity_id != ? AND signal_timestamp <= ? "
            "ORDER BY signal_timestamp DESC, opportunity_id DESC LIMIT 1",
            (trading_date, opportunity_id, created_at),
        ).fetchone()
        formed = None
        if previous is not None and values.get("breakout_at"):
            try:
                formed = int(
                    dt.datetime.fromisoformat(values["breakout_at"])
                    > dt.datetime.fromisoformat(previous["signal_timestamp"])
                )
            except ValueError:
                formed = None
        values["new_structure_formed"] = formed
        columns = ["opportunity_id", "created_at", *values]
        conn.execute(
            f"INSERT INTO opportunity_context ({', '.join(columns)}) "
            f"VALUES ({', '.join('?' for _ in columns)})",
            (opportunity_id, created_at, *values.values()),
        )
        seed = {"updated_at": created_at, "observations": 0, **excursion}
        columns = ["opportunity_id", *seed]
        conn.execute(
            f"INSERT INTO opportunity_excursions ({', '.join(columns)}) "
            f"VALUES ({', '.join('?' for _ in columns)})",
            (opportunity_id, *seed.values()),
        )

    def get_opportunity_context(self, opportunity_id: str) -> dict[str, typing.Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM opportunity_context WHERE opportunity_id = ?",
                (opportunity_id,),
            ).fetchone()
        return dict(row) if row else None

    def get_excursions(self, opportunity_id: str) -> dict[str, typing.Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM opportunity_excursions WHERE opportunity_id = ?",
                (opportunity_id,),
            ).fetchone()
        return dict(row) if row else None

    def update_excursions(
        self, opportunity_id: str, updated_at: dt.datetime,
        values: typing.Mapping[str, typing.Any],
    ) -> bool:
        """Persist the running MAE/MFE for an opportunity (idempotent overwrite)."""
        clean = validate_metrics(values, EXCURSION_COLUMNS)
        if not clean:
            return False
        assignments = ", ".join(f"{name} = ?" for name in clean)
        with self._tx() as conn:
            cursor = conn.execute(
                f"UPDATE opportunity_excursions SET updated_at = ?, {assignments} "
                "WHERE opportunity_id = ?",
                (updated_at.isoformat(), *clean.values(), opportunity_id),
            )
            return cursor.rowcount == 1

    # ------------------------------------------------------------ VX funnel
    VX_DISPOSITIONS = (
        "DETECTED", "ALERTED", "VALIDATION_REJECTED", "RISK_BLOCKED",
        "SKIPPED_ACTIVE", "EXPIRED",
    )

    def record_vx_signal(self, signal: typing.Any, detected_at: dt.datetime) -> bool:
        """Persist a newly DETECTED VX setup. Returns False if it already exists."""
        x, r = signal.expansion, signal.confirmation
        try:
            with self._tx() as conn:
                cursor = conn.execute(
                    "INSERT OR IGNORE INTO vx_signals (vx_signal_id, strategy, trading_date, "
                    "detected_at, module, direction, expansion_direction, expansion_start, "
                    "expansion_open, expansion_high, expansion_low, expansion_close, "
                    "confirmation_start, confirmation_open, confirmation_high, "
                    "confirmation_low, confirmation_close, atr, mean_prior_range, "
                    "stop_level, disposition, disposition_at) "
                    "VALUES (?,'VX',?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'DETECTED',?)",
                    (
                        signal.signal_id, detected_at.date().isoformat(),
                        signal.signal_time.isoformat(), signal.module, signal.direction,
                        signal.expansion_direction, x.start.isoformat(), x.open, x.high,
                        x.low, x.close, r.start.isoformat(), r.open, r.high, r.low, r.close,
                        float(signal.atr), float(signal.mean_prior_range),
                        float(signal.stop_level), detected_at.isoformat(),
                    ),
                )
                return cursor.rowcount == 1
        except sqlite3.Error as exc:
            raise StoreError(f"could not record VX signal: {exc}") from exc

    def finalize_vx_signal(
        self, vx_signal_id: str, disposition: str, reason: str, at: dt.datetime,
    ) -> bool:
        """Move a DETECTED setup to its final disposition (once). False if already final."""
        if disposition not in self.VX_DISPOSITIONS or disposition == "DETECTED":
            raise StoreError(f"invalid final VX disposition {disposition!r}")
        try:
            with self._tx() as conn:
                cursor = conn.execute(
                    "UPDATE vx_signals SET disposition = ?, disposition_at = ?, "
                    "disposition_reason = ? WHERE vx_signal_id = ? AND disposition = 'DETECTED'",
                    (disposition, at.isoformat(), clean_text(reason, 500), vx_signal_id),
                )
                return cursor.rowcount == 1
        except sqlite3.Error as exc:
            raise StoreError(f"could not finalize VX signal: {exc}") from exc

    def get_vx_signal(self, vx_signal_id: str) -> dict[str, typing.Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM vx_signals WHERE vx_signal_id = ?", (vx_signal_id,)
            ).fetchone()
        return dict(row) if row else None

    def pending_vx_signals(self) -> list[dict[str, typing.Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM vx_signals WHERE disposition = 'DETECTED' ORDER BY detected_at"
            ).fetchall()
        return [dict(row) for row in rows]

    def vx_signals_for_date(self, trading_date: dt.date) -> list[dict[str, typing.Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM vx_signals WHERE trading_date = ? ORDER BY detected_at",
                (trading_date.isoformat(),),
            ).fetchall()
        return [dict(row) for row in rows]

    def vx_funnel(self, trading_date: dt.date | None = None) -> dict[str, typing.Any]:
        """Separate counters for the VX lifecycle (optionally for one trading date)."""
        where, args = ("", ())
        if trading_date is not None:
            where, args = (" WHERE trading_date = ?", (trading_date.isoformat(),))
        funnel: dict[str, typing.Any] = {}
        with self._lock:
            counts = dict(self._conn.execute(
                "SELECT disposition, COUNT(*) FROM vx_signals" + where + " GROUP BY disposition",
                args,
            ).fetchall())
            funnel["detected"] = sum(counts.values())  # every setup ever detected
            funnel["pending"] = int(counts.get("DETECTED", 0))  # not yet resolved
            for name in self.VX_DISPOSITIONS:
                if name != "DETECTED":
                    funnel[name.lower()] = int(counts.get(name, 0))
            opp_where = " WHERE strategy = 'VX'" + (" AND trading_date = ?" if trading_date else "")
            outcomes = dict(self._conn.execute(
                "SELECT status, COUNT(*) FROM opportunities" + opp_where + " GROUP BY status", args,
            ).fetchall())
            funnel["opportunity_outcomes"] = {k: int(v) for k, v in outcomes.items()}
            funnel["alerts_sent"] = int(self._conn.execute(
                "SELECT COUNT(*) FROM notification_events n JOIN opportunities o "
                "ON o.opportunity_id = n.signal_id WHERE o.strategy = 'VX' "
                "AND n.idempotency_key LIKE 'alert:%' AND n.status = 'DELIVERED'"
                + (" AND o.trading_date = ?" if trading_date else ""), args,
            ).fetchone()[0])
            funnel["manual_executions"] = int(self._conn.execute(
                "SELECT COUNT(*) FROM manual_executions m JOIN opportunities o "
                "ON o.opportunity_id = m.opportunity_id WHERE o.strategy = 'VX' AND m.action = 'ENTRY'"
                + (" AND o.trading_date = ?" if trading_date else ""), args,
            ).fetchone()[0])
        return funnel

    def record_manual_execution(
        self, opportunity_id: str, action: str, executed_at: dt.datetime, price: float,
        quantity: int | None = None, note: str | None = None,
    ) -> int:
        """Optional: log a trade the user executed by hand. Never contacts a broker."""
        if self.get_opportunity(opportunity_id) is None:
            raise StoreError(f"unknown opportunity {opportunity_id!r}")
        try:
            with self._tx() as conn:
                cursor = conn.execute(
                    "INSERT INTO manual_executions (opportunity_id, action, executed_at, "
                    "price, quantity, note, recorded_at) VALUES (?,?,?,?,?,?,?)",
                    (opportunity_id, action, executed_at.isoformat(), float(price),
                     quantity, clean_text(note, 200) if note else None,
                     dt.datetime.now(dt.timezone.utc).isoformat()),
                )
                return int(cursor.lastrowid)
        except sqlite3.Error as exc:
            raise StoreError(f"could not record manual execution: {exc}") from exc

    def finalize_opportunity(
        self,
        opportunity_id: str,
        status: str,
        outcome_at: dt.datetime,
        observed_premium: float | None,
        detail: str,
        outcome_message: str | None = None,
        outcome_metrics: typing.Mapping[str, typing.Any] | None = None,
        exit_reason: str | None = None,
        exit_price_basis: str | None = None,
        excursions: typing.Mapping[str, typing.Any] | None = None,
    ) -> bool:
        """Move an ACTIVE opportunity to a terminal status exactly once.

        The conditional UPDATE (status = 'ACTIVE') makes concurrent or repeated
        finalization a no-op that returns False. In the same transaction the
        signal slot is released and, when `outcome_message` is given, the
        single outcome notification row is created - so one outcome yields at
        most one notification, whatever the retries or restarts.
        """
        if status not in TERMINAL_OPPORTUNITY_STATUSES:
            raise StoreError(f"{status!r} is not a terminal opportunity status")
        message = clean_message(outcome_message) if outcome_message else None
        metrics = (
            None if outcome_metrics is None
            else validate_metrics(outcome_metrics, OUTCOME_METRIC_COLUMNS)
        )
        stamp = outcome_at.isoformat()
        with self._tx() as conn:
            cursor = conn.execute(
                "UPDATE opportunities SET status = ?, outcome_at = ?, "
                "observed_premium = ?, outcome_detail = ?, exit_reason = ?, "
                "exit_price_basis = ? "
                "WHERE opportunity_id = ? AND status = 'ACTIVE'",
                (
                    status, stamp,
                    None if observed_premium is None else float(observed_premium),
                    clean_text(detail),
                    clean_text(exit_reason, 40) if exit_reason else None,
                    clean_text(exit_price_basis, 40) if exit_price_basis else None,
                    opportunity_id,
                ),
            )
            if cursor.rowcount != 1:
                return False
            conn.execute(
                "UPDATE signals SET status = 'CLOSED' WHERE id = ? AND status = 'ACTIVE'",
                (opportunity_id,),
            )
            conn.execute(
                "INSERT INTO signal_events (signal_id, event_type, event_at, "
                "details_json) VALUES (?, 'OUTCOME', ?, ?)",
                (
                    opportunity_id, stamp,
                    _validate_details(
                        {"from_status": "ACTIVE", "to_status": status,
                         "reason": detail}
                    ),
                ),
            )
            if message is not None:
                conn.execute(
                    "INSERT OR IGNORE INTO notification_events (signal_id, channel, "
                    "idempotency_key, status, attempt_count, message_text, "
                    "created_at) VALUES (?, 'telegram', ?, 'PENDING', 0, ?, ?)",
                    (opportunity_id, f"outcome:{opportunity_id}:{status}", message, stamp),
                )
            if metrics is not None:
                self._upsert_outcome_metrics(conn, opportunity_id, stamp, metrics)
            if excursions:
                clean = validate_metrics(excursions, EXCURSION_COLUMNS)
                assignments = ", ".join(f"{name} = ?" for name in clean)
                conn.execute(
                    f"UPDATE opportunity_excursions SET updated_at = ?, {assignments} "
                    "WHERE opportunity_id = ?",
                    (stamp, *clean.values(), opportunity_id),
                )
            return True

    # ------------------------------------------------- data-quality events
    def record_data_quality_event(
        self,
        event_at: dt.datetime,
        event_type: str,
        severity: str,
        summary: str,
        instrument_key: str | None = None,
    ) -> None:
        if severity not in SEVERITIES:
            raise StoreError(f"severity must be one of {SEVERITIES}")
        with self._tx() as conn:
            conn.execute(
                "INSERT INTO data_quality_events (event_at, instrument_key, "
                "event_type, severity, summary) VALUES (?, ?, ?, ?, ?)",
                (
                    event_at.isoformat(), instrument_key,
                    clean_text(event_type, 60), severity,
                    clean_text(summary, _SUMMARY_LIMIT),
                ),
            )

    def data_quality_events(self, limit: int = 50) -> list[dict[str, typing.Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM data_quality_events ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(row) for row in rows]

    # ------------------------------------------------------------ retention
    # ------------------------------------------------------------ M1-CONF
    @staticmethod
    def _alert_m1_setup(
        conn: sqlite3.Connection, setup_id: str, opportunity_id: str, at: str,
    ) -> None:
        """Inside record_signal_outcome's transaction: ALERTED + start the cooldown."""
        row = conn.execute(
            "SELECT direction, confirmation_start FROM m1_setups WHERE setup_id = ? "
            "AND status = 'ARMED' AND confirmation_start IS NOT NULL",
            (setup_id,),
        ).fetchone()
        if row is None:
            # Raising rolls back the whole alert: an alert can never exist for a setup
            # that is not a confirmed, undecided M1-CONF signal.
            raise StoreError(f"M1 setup {setup_id!r} is not a confirmed signal awaiting a decision")
        conn.execute(
            "UPDATE m1_setups SET status = 'ALERTED', status_at = ?, status_reason = ?, "
            "opportunity_id = ? WHERE setup_id = ?",
            (at, "alert recorded and queued for Telegram", opportunity_id, setup_id),
        )
        conn.execute(
            "INSERT INTO m1_cooldowns (direction, last_signal_start, setup_id, updated_at) "
            "VALUES (?, ?, ?, ?) ON CONFLICT(direction) DO UPDATE SET "
            "last_signal_start = excluded.last_signal_start, setup_id = excluded.setup_id, "
            "updated_at = excluded.updated_at "
            "WHERE excluded.last_signal_start > m1_cooldowns.last_signal_start",
            (row["direction"], row["confirmation_start"], setup_id, at),
        )

    def apply_m1_events(
        self, events: typing.Sequence[typing.Any], last_evaluated: dt.datetime | None,
        at: dt.datetime,
    ) -> dict[str, int]:
        """Persist one engine step atomically: lifecycle events plus the evaluated mark.

        Guards make every write idempotent: a setup is inserted once, only an ARMED,
        unconfirmed setup can be cancelled, expired or confirmed, and the evaluated
        mark never moves backwards. Returns how many rows each event kind changed.
        """
        stamp = at.isoformat()
        changed = {"ARMED": 0, "CANCELLED": 0, "EXPIRED": 0, "CONFIRMED": 0}
        try:
            with self._tx() as conn:
                for event in events:
                    setup = event.setup
                    c = setup.candle
                    if event.kind == "ARMED":
                        cursor = conn.execute(
                            "INSERT OR IGNORE INTO m1_setups (setup_id, trading_date, direction, "
                            "setup_start, setup_open, setup_high, setup_low, setup_close, ema20, "
                            "setup_atr, session_bar, armed_at, status, status_at, status_reason) "
                            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,'ARMED',?,?)",
                            (setup.setup_id, c.start.date().isoformat(), setup.direction,
                             c.start.isoformat(), c.open, c.high, c.low, c.close,
                             float(setup.ema20), float(setup.atr), int(setup.session_bar),
                             stamp, stamp, clean_text(event.reason, 500)),
                        )
                    elif event.kind in ("CANCELLED", "EXPIRED"):
                        cursor = conn.execute(
                            "UPDATE m1_setups SET status = ?, status_at = ?, status_reason = ?, "
                            "resolved_bar_start = ? WHERE setup_id = ? AND status = 'ARMED' "
                            "AND confirmation_start IS NULL",
                            (event.kind, stamp, clean_text(event.reason, 500),
                             event.candle_start.isoformat(), setup.setup_id),
                        )
                    elif event.kind == "CONFIRMED":
                        sig = event.signal
                        r = sig.confirmation
                        cursor = conn.execute(
                            "UPDATE m1_setups SET confirmation_start = ?, confirmation_open = ?, "
                            "confirmation_high = ?, confirmation_low = ?, confirmation_close = ?, "
                            "confirmation_atr = ?, entry_reference = ?, raw_stop = ?, "
                            "stop_level = ?, signal_time = ?, confirmed_at = ?, status_at = ?, "
                            "status_reason = ?, resolved_bar_start = ? WHERE setup_id = ? "
                            "AND status = 'ARMED' AND confirmation_start IS NULL",
                            (r.start.isoformat(), r.open, r.high, r.low, r.close,
                             float(sig.atr), float(sig.entry_reference), float(sig.raw_stop),
                             float(sig.stop_level), sig.signal_time.isoformat(), stamp, stamp,
                             clean_text(event.reason, 500), r.start.isoformat(), setup.setup_id),
                        )
                    else:
                        raise StoreError(f"unknown M1 event kind {event.kind!r}")
                    changed[event.kind] += cursor.rowcount
                if last_evaluated is not None:
                    conn.execute(
                        "INSERT INTO m1_engine_state (id, last_evaluated, updated_at) "
                        "VALUES (1, ?, ?) ON CONFLICT(id) DO UPDATE SET "
                        "last_evaluated = excluded.last_evaluated, updated_at = excluded.updated_at "
                        "WHERE m1_engine_state.last_evaluated IS NULL "
                        "OR excluded.last_evaluated > m1_engine_state.last_evaluated",
                        (last_evaluated.isoformat(), stamp),
                    )
        except sqlite3.Error as exc:
            raise StoreError(f"could not persist M1 events: {exc}") from exc
        return changed

    def finalize_m1_signal(
        self, setup_id: str, status: str, reason: str, at: dt.datetime,
    ) -> bool:
        """Close a confirmed, undecided signal that did not alert (once)."""
        if status not in M1_DECISION_STATUSES:
            raise StoreError(f"invalid M1 decision status {status!r}")
        try:
            with self._tx() as conn:
                cursor = conn.execute(
                    "UPDATE m1_setups SET status = ?, status_at = ?, status_reason = ? "
                    "WHERE setup_id = ? AND status = 'ARMED' AND confirmation_start IS NOT NULL",
                    (status, at.isoformat(), clean_text(reason, 500), setup_id),
                )
                return cursor.rowcount == 1
        except sqlite3.Error as exc:
            raise StoreError(f"could not finalize M1 signal: {exc}") from exc

    def m1_restart_state(self) -> dict[str, typing.Any]:
        """Everything needed to rebuild the M1 engine state after a restart."""
        with self._lock:
            armed = [dict(r) for r in self._conn.execute(
                "SELECT * FROM m1_setups WHERE status = 'ARMED' AND confirmation_start IS NULL "
                "ORDER BY setup_start"
            ).fetchall()]
            pending = [dict(r) for r in self._conn.execute(
                "SELECT * FROM m1_setups WHERE status = 'ARMED' AND confirmation_start IS NOT NULL "
                "ORDER BY confirmation_start"
            ).fetchall()]
            cooldowns = {r["direction"]: r["last_signal_start"] for r in self._conn.execute(
                "SELECT direction, last_signal_start FROM m1_cooldowns"
            ).fetchall()}
            row = self._conn.execute(
                "SELECT last_evaluated FROM m1_engine_state WHERE id = 1"
            ).fetchone()
        return {
            "armed": armed, "pending": pending, "cooldowns": cooldowns,
            "last_evaluated": row["last_evaluated"] if row else None,
        }

    def get_m1_setup(self, setup_id: str) -> dict[str, typing.Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM m1_setups WHERE setup_id = ?", (setup_id,)
            ).fetchone()
        return dict(row) if row else None

    def m1_setups_for_date(self, trading_date: dt.date) -> list[dict[str, typing.Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM m1_setups WHERE trading_date = ? ORDER BY setup_start",
                (trading_date.isoformat(),),
            ).fetchall()
        return [dict(row) for row in rows]

    def m1_funnel(self, trading_date: dt.date | None = None) -> dict[str, typing.Any]:
        """M1-CONF lifecycle counters (optionally for one trading date)."""
        where, args = ("", ())
        if trading_date is not None:
            where, args = (" WHERE trading_date = ?", (trading_date.isoformat(),))
        with self._lock:
            counts = {
                (r[0], bool(r[1])): int(r[2]) for r in self._conn.execute(
                    "SELECT status, confirmation_start IS NOT NULL, COUNT(*) FROM m1_setups"
                    + where + " GROUP BY 1, 2", args,
                ).fetchall()
            }
            cooldown_blocked = int(self._conn.execute(
                "SELECT COUNT(*) FROM m1_setups" + (where or " WHERE 1=1")
                + " AND status = 'CANCELLED' AND status_reason LIKE 'COOLDOWN_BLOCKED%'", args,
            ).fetchone()[0])
            opp_where = " WHERE strategy = 'M1-CONF'" + (" AND trading_date = ?" if trading_date else "")
            outcomes = dict(self._conn.execute(
                "SELECT status, COUNT(*) FROM opportunities" + opp_where + " GROUP BY status", args,
            ).fetchall())
        funnel: dict[str, typing.Any] = {"setups": sum(counts.values())}
        funnel["armed"] = counts.get(("ARMED", False), 0)
        funnel["confirmed_pending_decision"] = counts.get(("ARMED", True), 0)
        funnel["confirmed"] = sum(v for (status, confirmed), v in counts.items() if confirmed)
        for status in M1_STATUSES[1:]:
            funnel[status.lower()] = sum(v for (st, _), v in counts.items() if st == status)
        funnel["cancelled_cooldown_blocked"] = cooldown_blocked
        funnel["opportunity_outcomes"] = {k: int(v) for k, v in outcomes.items()}
        return funnel

    def cleanup(
        self,
        now: dt.datetime,
        event_retention_days: int,
        signal_retention_days: int,
    ) -> dict[str, int]:
        """Prune old operational rows; active signals are never removed."""
        if event_retention_days < 1 or signal_retention_days < event_retention_days:
            raise StoreError(
                "retention must satisfy 1 <= event days <= signal days"
            )
        event_cutoff = (now - dt.timedelta(days=event_retention_days)).isoformat()
        signal_cutoff_date = (
            now.date() - dt.timedelta(days=signal_retention_days)
        ).isoformat()
        removed: dict[str, int] = {}
        with self._tx() as conn:
            removed["data_quality_events"] = conn.execute(
                "DELETE FROM data_quality_events WHERE datetime(event_at) < datetime(?)",
                (event_cutoff,),
            ).rowcount
            removed["notification_events"] = conn.execute(
                "DELETE FROM notification_events WHERE status = 'DELIVERED' "
                "AND datetime(delivered_at) < datetime(?)",
                (event_cutoff,),
            ).rowcount
            removed["system_notices"] = conn.execute(
                "DELETE FROM notification_events WHERE signal_id IS NULL "
                "AND datetime(created_at) < datetime(?)",
                (event_cutoff,),
            ).rowcount
            removed["signal_events"] = conn.execute(
                "DELETE FROM signal_events WHERE datetime(event_at) < datetime(?) "
                "AND signal_id IN (SELECT id FROM signals WHERE status = 'CLOSED')",
                (event_cutoff,),
            ).rowcount
            removed["signals"] = conn.execute(
                "DELETE FROM signals WHERE status = 'CLOSED' AND trading_date < ?",
                (signal_cutoff_date,),
            ).rowcount
            removed["daily_state"] = conn.execute(
                "DELETE FROM daily_state WHERE trading_date < ?",
                (signal_cutoff_date,),
            ).rowcount
        return removed
