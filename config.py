"""Typed application configuration loading and validation.

Phase 0 scope:
- Load configuration from environment variables (optionally via a local .env file).
- Validate required configuration at startup with readable errors.
- Never expose secret values (Upstox token, Telegram bot token) through repr or logs.
"""

from __future__ import annotations

import os
import re
import typing
from dataclasses import dataclass
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from data.feed_window import overlaps_session

try:  # python-dotenv is a declared dependency; the guard keeps import-time crashes away.
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover - only hit in broken environments
    load_dotenv = None  # type: ignore[assignment]

REQUIRED_ENV_KEYS: tuple[str, ...] = (
    "UPSTOX_ACCESS_TOKEN",
    "TELEGRAM_BOT_TOKEN",
    "TELEGRAM_CHAT_ID",
)

_TIME_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")

_REDACTED = "<redacted>"


class ConfigError(Exception):
    """Raised when the application configuration is missing or invalid."""


def mask_secret(value: str) -> str:
    """Return a safe, non-revealing representation of a secret value."""
    if not value:
        return "<empty>"
    return _REDACTED


@dataclass(frozen=True)
class UpstoxConfig:
    access_token: str

    def __repr__(self) -> str:  # pragma: no cover - trivial
        return f"UpstoxConfig(access_token={mask_secret(self.access_token)})"


@dataclass(frozen=True)
class TelegramConfig:
    bot_token: str
    chat_id: str

    def __repr__(self) -> str:  # pragma: no cover - trivial
        return (
            f"TelegramConfig(bot_token={mask_secret(self.bot_token)}, "
            f"chat_id={mask_secret(self.chat_id)})"
        )


@dataclass(frozen=True)
class TradingConfig:
    timezone: str
    market_open: str
    market_close: str
    max_daily_trades: int
    alert_score_threshold: int


@dataclass(frozen=True)
class RegimeConfig:
    min_candles: int
    trend_consistency: float
    trend_atr_multiple: float
    ranging_atr_multiple: float
    volatility_expansion_threshold: float
    volatility_immediate_threshold: float
    whipsaw_alternation: float
    confirm_cycles: int


@dataclass(frozen=True)
class MarketConfig:
    status_exchange: str
    poll_seconds: float


@dataclass(frozen=True)
class NotifyConfig:
    lifecycle_notices: bool
    send_enabled: bool
    max_alert_age_seconds: float
    max_attempts: int
    retry_base_seconds: float
    retry_max_seconds: float
    request_timeout_seconds: float


@dataclass(frozen=True)
class OpportunityConfig:
    close_time: str
    max_price_age_seconds: float


@dataclass(frozen=True)
class StoreConfig:
    event_retention_days: int
    signal_retention_days: int


@dataclass(frozen=True)
class RiskConfig:
    last_entry_time: str
    required_segment: str
    lots: int
    target_r_multiple: float
    min_reward_risk: float
    max_loss_per_trade: float
    brokerage_per_order: float
    fees_percent: float
    slippage_points: float
    max_spot_drift_points: float


@dataclass(frozen=True)
class OptionsConfig:
    strike_offsets: tuple[int, ...]
    max_spread_percent: float
    min_bid_qty: int
    min_volume: int
    min_oi: float
    min_premium: float
    max_quote_age_seconds: float
    expiry_day_cutoff: str
    min_minutes_to_close: int
    min_abs_delta: float
    max_abs_delta: float
    require_premium_confirmation: bool


@dataclass(frozen=True)
class ScoringConfig:
    weight_structure: float
    weight_setup: float
    weight_momentum: float
    weight_option_premium: float
    weight_vwap: float
    weight_participation: float
    weight_volatility: float
    alert_threshold: float
    min_coverage_percent: float
    min_option_contracts: int


@dataclass(frozen=True)
class SetupConfig:
    lookback_candles: int
    breakout_buffer_points: float
    retest_tolerance_points: float
    max_retest_candles: int
    expiry_minutes: int
    rejection_buffer_points: float
    confirm_candles: int
    min_oi_contracts: int


@dataclass(frozen=True)
class DataQualityConfig:
    warmup_minutes: int
    gap_window_minutes: int


@dataclass(frozen=True)
class FeedConfig:
    mode: str
    stale_after_seconds: int
    chunk_size: int
    reconnect_base_seconds: float
    reconnect_max_attempts: int
    # Daily window (exchange time, "HH:MM") in which the feed is not connected.
    pause_start: str | None = None
    pause_end: str | None = None

    @property
    def pause_window(self) -> tuple[str, str] | None:
        if self.pause_start and self.pause_end:
            return (self.pause_start, self.pause_end)
        return None


@dataclass(frozen=True)
class MonitoringConfig:
    index_name: str  # underlying symbol: index name or NSE equity symbol
    strike_span: int
    underlying_type: str = "index"  # "index" or "equity"
    min_days_to_expiry: int = 0  # skip expiries closer than this (calendar days)

    @property
    def display_name(self) -> str:
        """Underlying label for user-facing text ("NIFTY" for NIFTY 50)."""
        name = " ".join(self.index_name.upper().split())
        return "NIFTY" if name == "NIFTY 50" else name


@dataclass(frozen=True)
class AppConfig:
    upstox: UpstoxConfig
    telegram: TelegramConfig
    trading: TradingConfig
    monitoring: MonitoringConfig
    feed: FeedConfig
    data_quality: DataQualityConfig
    regime: RegimeConfig
    setup: SetupConfig
    scoring: ScoringConfig
    options: OptionsConfig
    risk: RiskConfig
    store: StoreConfig
    notify: NotifyConfig
    opportunity: OpportunityConfig
    market: MarketConfig
    database_path: str
    log_level: str
    log_dir: str
    diagnostics_enabled: bool


    def startup_summary(self) -> dict[str, typing.Any]:
        """Non-secret configuration summary safe to log at startup."""
        return {
            "timezone": self.trading.timezone,
            "market_open": self.trading.market_open,
            "market_close": self.trading.market_close,
            "max_daily_trades": self.trading.max_daily_trades,
            "alert_score_threshold": self.trading.alert_score_threshold,
            "index_name": self.monitoring.index_name,
            "underlying_type": self.monitoring.underlying_type,
            "min_days_to_expiry": self.monitoring.min_days_to_expiry,
            "strike_span": self.monitoring.strike_span,
            "feed_mode": self.feed.mode,
            "feed_pause_window": (
                f"{self.feed.pause_start}-{self.feed.pause_end}"
                if self.feed.pause_window else "off"
            ),
            "warmup_minutes": self.data_quality.warmup_minutes,
            "gap_window_minutes": self.data_quality.gap_window_minutes,
            "regime_min_candles": self.regime.min_candles,
            "regime_confirm_cycles": self.regime.confirm_cycles,
            "setup_lookback_candles": self.setup.lookback_candles,
            "setup_expiry_minutes": self.setup.expiry_minutes,
            "score_alert_threshold": self.scoring.alert_threshold,
            "score_min_coverage_percent": self.scoring.min_coverage_percent,
            "option_strike_offsets": list(self.options.strike_offsets),
            "option_max_spread_percent": self.options.max_spread_percent,
            "risk_min_reward_risk": self.risk.min_reward_risk,
            "risk_max_loss_per_trade": self.risk.max_loss_per_trade,
            "risk_last_entry_time": self.risk.last_entry_time,
            "telegram_send_enabled": self.notify.send_enabled,
            "telegram_lifecycle_notices": self.notify.lifecycle_notices,
            "market_status_exchange": self.market.status_exchange,
            "market_status_poll_seconds": self.market.poll_seconds,
            "telegram_max_alert_age_seconds": self.notify.max_alert_age_seconds,
            "opportunity_close_time": self.opportunity.close_time,
            "opportunity_max_price_age_seconds": self.opportunity.max_price_age_seconds,
            "store_event_retention_days": self.store.event_retention_days,
            "store_signal_retention_days": self.store.signal_retention_days,
            "database_path": self.database_path,
            "log_level": self.log_level,
            "log_dir": self.log_dir,
            "diagnostics_enabled": self.diagnostics_enabled,
        }


def _env_str(env: typing.Mapping[str, str], key: str, default: str) -> str:
    value = env.get(key)
    if value is None or value.strip() == "":
        return default
    return value.strip()


def _env_int(
    env: typing.Mapping[str, str],
    key: str,
    default: int,
    minimum: int,
    maximum: int,
) -> int:
    raw = env.get(key)
    if raw is None or raw.strip() == "":
        return default
    try:
        parsed = int(raw.strip())
    except ValueError as exc:
        raise ConfigError(
            f"Configuration variable {key} must be an integer, got {raw!r}."
        ) from exc
    if not minimum <= parsed <= maximum:
        raise ConfigError(
            f"Configuration variable {key} must be between {minimum} and "
            f"{maximum}, got {parsed}."
        )
    return parsed


def _validate_time(key: str, value: str) -> None:
    if not _TIME_RE.match(value):
        raise ConfigError(
            f"Configuration variable {key} must be in 24-hour HH:MM format, "
            f"got {value!r}."
        )


def _validate_timezone(name: str) -> None:
    try:
        ZoneInfo(name)
    except ZoneInfoNotFoundError as exc:
        raise ConfigError(
            f"Configuration variable TIMEZONE is not a valid IANA timezone: "
            f"{name!r}."
        ) from exc


def _env_float(
    env: typing.Mapping[str, str],
    key: str,
    default: float,
    minimum: float,
    maximum: float,
) -> float:
    raw = env.get(key)
    if raw is None or raw.strip() == "":
        return default
    try:
        parsed = float(raw.strip())
    except ValueError as exc:
        raise ConfigError(
            f"Configuration variable {key} must be a number, got {raw!r}."
        ) from exc
    if not minimum <= parsed <= maximum:
        raise ConfigError(
            f"Configuration variable {key} must be between {minimum} and "
            f"{maximum}, got {parsed}."
        )
    return parsed


def _env_int_list(
    env: typing.Mapping[str, str], key: str, default: tuple[int, ...]
) -> tuple[int, ...]:
    raw = env.get(key)
    if raw is None or raw.strip() == "":
        return default
    values: list[int] = []
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            value = int(part)
        except ValueError as exc:
            raise ConfigError(
                f"Configuration variable {key} must be comma-separated "
                f"integers, got {raw!r}."
            ) from exc
        if not -10 <= value <= 10:
            raise ConfigError(
                f"Configuration variable {key} offsets must be within -10..10, "
                f"got {value}."
            )
        if value not in values:
            values.append(value)
    if not values:
        raise ConfigError(f"Configuration variable {key} lists no offsets.")
    return tuple(values)


def _validate_feed_mode(mode: str) -> None:
    if mode not in ("ltpc", "full"):
        raise ConfigError(
            f"Configuration variable FEED_MODE must be 'ltpc' or 'full'; "
            f"got {mode!r}."
        )


def _validate_log_level(level: str) -> None:
    if level.upper() not in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
        raise ConfigError(
            f"Configuration variable LOG_LEVEL must be one of DEBUG, INFO, "
            f"WARNING, ERROR, CRITICAL; got {level!r}."
        )


def missing_required_keys(env: typing.Mapping[str, str]) -> list[str]:
    """Return required configuration keys that are absent or blank."""
    return [key for key in REQUIRED_ENV_KEYS if not (env.get(key) or "").strip()]


def load_config(env: typing.Mapping[str, str] | None = None) -> AppConfig:
    """Load and validate the application configuration.

    Raises ConfigError with a readable message when required variables are
    missing or any optional variable has an invalid value.
    """
    if env is None:
        if load_dotenv is not None:
            load_dotenv()
        env = os.environ

    missing = missing_required_keys(env)
    if missing:
        raise ConfigError(
            "Missing required configuration variables: "
            + ", ".join(missing)
            + ". Copy .env.example to .env and fill in real values. "
            "Values are never logged."
        )

    timezone = _env_str(env, "TIMEZONE", "Asia/Kolkata")
    _validate_timezone(timezone)

    market_open = _env_str(env, "MARKET_OPEN", "09:15")
    market_close = _env_str(env, "MARKET_CLOSE", "15:30")
    _validate_time("MARKET_OPEN", market_open)
    _validate_time("MARKET_CLOSE", market_close)
    if market_open >= market_close:
        raise ConfigError(
            "MARKET_OPEN must be earlier than MARKET_CLOSE "
            f"(got {market_open} -> {market_close})."
        )

    log_level = _env_str(env, "LOG_LEVEL", "INFO")
    _validate_log_level(log_level)

    underlying_type = _env_str(env, "UNDERLYING_TYPE", "index").lower()
    if underlying_type not in ("index", "equity"):
        raise ConfigError(
            "Configuration variable UNDERLYING_TYPE must be 'index' or 'equity'; "
            f"got {underlying_type!r}."
        )
    # UNDERLYING_SYMBOL wins; NIFTY_INDEX_NAME stays as a backward-compatible
    # fallback so existing .env files keep working unchanged.
    explicit_symbol = _env_str(
        env, "UNDERLYING_SYMBOL", _env_str(env, "NIFTY_INDEX_NAME", "")
    )
    if underlying_type == "equity" and not explicit_symbol:
        raise ConfigError(
            "UNDERLYING_TYPE=equity requires UNDERLYING_SYMBOL "
            "(an NSE trading symbol such as SUNPHARMA)."
        )
    underlying_symbol = explicit_symbol or "NIFTY 50"

    feed_mode = _env_str(env, "FEED_MODE", "full")
    _validate_feed_mode(feed_mode)
    pause_start = _env_str(env, "FEED_PAUSE_START", "")
    pause_end = _env_str(env, "FEED_PAUSE_END", "")
    if pause_start or pause_end:
        if not (pause_start and pause_end):
            raise ConfigError(
                "FEED_PAUSE_START and FEED_PAUSE_END must be set together."
            )
        _validate_time("FEED_PAUSE_START", pause_start)
        _validate_time("FEED_PAUSE_END", pause_end)
        if pause_start == pause_end:
            raise ConfigError("FEED_PAUSE_START and FEED_PAUSE_END must differ.")
        if overlaps_session(pause_start, pause_end, market_open, market_close):
            raise ConfigError(
                "The feed pause window must not overlap trading hours "
                f"({market_open}-{market_close}); got {pause_start}-{pause_end}."
            )

    expiry_cutoff = _env_str(env, "OPTION_EXPIRY_DAY_CUTOFF", "14:30")
    _validate_time("OPTION_EXPIRY_DAY_CUTOFF", expiry_cutoff)
    strike_offsets = _env_int_list(env, "OPTION_STRIKE_OFFSETS", (0, 1))
    min_abs_delta = _env_float(
        env, "OPTION_MIN_ABS_DELTA", default=0.25, minimum=0.0, maximum=1.0
    )
    max_abs_delta = _env_float(
        env, "OPTION_MAX_ABS_DELTA", default=0.75, minimum=0.0, maximum=1.0
    )
    if min_abs_delta >= max_abs_delta:
        raise ConfigError(
            "OPTION_MIN_ABS_DELTA must be lower than OPTION_MAX_ABS_DELTA "
            f"(got {min_abs_delta} and {max_abs_delta})."
        )

    event_retention_days = _env_int(
        env, "STORE_EVENT_RETENTION_DAYS", default=30, minimum=1, maximum=3650
    )
    signal_retention_days = _env_int(
        env, "STORE_SIGNAL_RETENTION_DAYS", default=365, minimum=1, maximum=3650
    )
    if signal_retention_days < event_retention_days:
        raise ConfigError(
            "STORE_SIGNAL_RETENTION_DAYS must not be shorter than "
            "STORE_EVENT_RETENTION_DAYS "
            f"(got {signal_retention_days} and {event_retention_days})."
        )

    opportunity_close_time = _env_str(env, "OPPORTUNITY_CLOSE_TIME", "15:30")
    _validate_time("OPPORTUNITY_CLOSE_TIME", opportunity_close_time)
    if not market_open < opportunity_close_time <= market_close:
        raise ConfigError(
            "OPPORTUNITY_CLOSE_TIME must fall after MARKET_OPEN and not after "
            f"MARKET_CLOSE (got {opportunity_close_time})."
        )
    status_exchange = _env_str(env, "MARKET_STATUS_EXCHANGE", "NFO")
    if not re.fullmatch(r"[A-Z_]{2,12}", status_exchange):
        raise ConfigError(
            "MARKET_STATUS_EXCHANGE must be an exchange code such as NFO or NSE "
            f"(got {status_exchange!r})."
        )
    retry_base = _env_float(
        env, "TELEGRAM_RETRY_BASE_SECONDS", default=5.0, minimum=1.0, maximum=600.0
    )
    retry_max = _env_float(
        env, "TELEGRAM_RETRY_MAX_SECONDS", default=120.0, minimum=1.0, maximum=3600.0
    )
    if retry_max < retry_base:
        raise ConfigError(
            "TELEGRAM_RETRY_MAX_SECONDS must not be shorter than "
            f"TELEGRAM_RETRY_BASE_SECONDS (got {retry_max} and {retry_base})."
        )

    last_entry_time = _env_str(env, "RISK_LAST_ENTRY_TIME", "15:00")
    _validate_time("RISK_LAST_ENTRY_TIME", last_entry_time)
    if not market_open < last_entry_time <= market_close:
        raise ConfigError(
            "RISK_LAST_ENTRY_TIME must fall after MARKET_OPEN and not after "
            f"MARKET_CLOSE (got {last_entry_time})."
        )

    return AppConfig(
        upstox=UpstoxConfig(
            access_token=(env.get("UPSTOX_ACCESS_TOKEN") or "").strip(),
        ),
        telegram=TelegramConfig(
            bot_token=(env.get("TELEGRAM_BOT_TOKEN") or "").strip(),
            chat_id=(env.get("TELEGRAM_CHAT_ID") or "").strip(),
        ),
        trading=TradingConfig(
            timezone=timezone,
            market_open=market_open,
            market_close=market_close,
            max_daily_trades=_env_int(
                env, "MAX_DAILY_TRADES", default=2, minimum=0, maximum=50
            ),
            alert_score_threshold=_env_int(
                env, "ALERT_SCORE_THRESHOLD", default=75, minimum=0, maximum=100
            ),
        ),
        monitoring=MonitoringConfig(
            index_name=underlying_symbol,
            strike_span=_env_int(
                env, "MONITOR_STRIKE_SPAN", default=15, minimum=1, maximum=100
            ),
            underlying_type=underlying_type,
            min_days_to_expiry=_env_int(
                env, "OPTION_MIN_DAYS_TO_EXPIRY", default=0, minimum=0, maximum=30
            ),
        ),
        feed=FeedConfig(
            mode=feed_mode,
            stale_after_seconds=_env_int(
                env, "STALE_FEED_SECONDS", default=15, minimum=1, maximum=600
            ),
            chunk_size=_env_int(
                env, "FEED_CHUNK_SIZE", default=500, minimum=1, maximum=2000
            ),
            reconnect_base_seconds=_env_float(
                env,
                "FEED_RECONNECT_BASE_SECONDS",
                default=1.0,
                minimum=0.1,
                maximum=60.0,
            ),
            reconnect_max_attempts=_env_int(
                env,
                "FEED_RECONNECT_MAX_ATTEMPTS",
                default=10,
                minimum=1,
                maximum=100,
            ),
            pause_start=pause_start or None,
            pause_end=pause_end or None,
        ),
        data_quality=DataQualityConfig(
            warmup_minutes=_env_int(
                env, "CANDLE_WARMUP_MINUTES", default=60, minimum=1, maximum=600
            ),
            gap_window_minutes=_env_int(
                env, "CANDLE_GAP_WINDOW_MINUTES", default=15, minimum=1, maximum=120
            ),
        ),
        regime=RegimeConfig(
            min_candles=_env_int(
                env, "REGIME_MIN_CANDLES", default=30, minimum=5, maximum=300
            ),
            trend_consistency=_env_float(
                env, "REGIME_TREND_CONSISTENCY", default=0.6,
                minimum=0.3, maximum=1.0,
            ),
            trend_atr_multiple=_env_float(
                env, "REGIME_TREND_ATR_MULT", default=1.5,
                minimum=0.1, maximum=10.0,
            ),
            ranging_atr_multiple=_env_float(
                env, "REGIME_RANGING_ATR_MULT", default=0.8,
                minimum=0.1, maximum=10.0,
            ),
            volatility_expansion_threshold=_env_float(
                env, "REGIME_VOL_EXPANSION", default=1.5,
                minimum=1.01, maximum=10.0,
            ),
            volatility_immediate_threshold=_env_float(
                env, "REGIME_VOL_IMMEDIATE", default=2.0,
                minimum=1.1, maximum=20.0,
            ),
            whipsaw_alternation=_env_float(
                env, "REGIME_WHIPSAW_ALTERNATION", default=0.6,
                minimum=0.0, maximum=1.0,
            ),
            confirm_cycles=_env_int(
                env, "REGIME_CONFIRM_CYCLES", default=2, minimum=1, maximum=10
            ),
        ),
        setup=SetupConfig(
            lookback_candles=_env_int(
                env, "SETUP_LOOKBACK_CANDLES", default=20, minimum=5, maximum=100
            ),
            breakout_buffer_points=_env_float(
                env, "SETUP_BREAKOUT_BUFFER_POINTS", default=10.0,
                minimum=0.05, maximum=100.0,
            ),
            retest_tolerance_points=_env_float(
                env, "SETUP_RETEST_TOLERANCE_POINTS", default=10.0,
                minimum=0.0, maximum=100.0,
            ),
            max_retest_candles=_env_int(
                env, "SETUP_MAX_RETEST_CANDLES", default=5, minimum=1, maximum=20
            ),
            expiry_minutes=_env_int(
                env, "SETUP_EXPIRY_MINUTES", default=45, minimum=5, maximum=240
            ),
            rejection_buffer_points=_env_float(
                env, "SETUP_REJECTION_BUFFER_POINTS", default=5.0,
                minimum=0.05, maximum=100.0,
            ),
            confirm_candles=_env_int(
                env, "SETUP_CONFIRM_CANDLES", default=1, minimum=0, maximum=3
            ),
            min_oi_contracts=_env_int(
                env, "SETUP_MIN_OI_CONTRACTS", default=5, minimum=1, maximum=50
            ),
        ),
        scoring=ScoringConfig(
            weight_structure=_env_float(
                env, "SCORE_WEIGHT_STRUCTURE", default=25.0,
                minimum=0.0, maximum=100.0,
            ),
            weight_setup=_env_float(
                env, "SCORE_WEIGHT_SETUP", default=20.0,
                minimum=0.0, maximum=100.0,
            ),
            weight_momentum=_env_float(
                env, "SCORE_WEIGHT_MOMENTUM", default=15.0,
                minimum=0.0, maximum=100.0,
            ),
            weight_option_premium=_env_float(
                env, "SCORE_WEIGHT_OPTION_PREMIUM", default=15.0,
                minimum=0.0, maximum=100.0,
            ),
            weight_vwap=_env_float(
                env, "SCORE_WEIGHT_VWAP", default=10.0,
                minimum=0.0, maximum=100.0,
            ),
            weight_participation=_env_float(
                env, "SCORE_WEIGHT_PARTICIPATION", default=10.0,
                minimum=0.0, maximum=100.0,
            ),
            weight_volatility=_env_float(
                env, "SCORE_WEIGHT_VOLATILITY", default=5.0,
                minimum=0.0, maximum=100.0,
            ),
            alert_threshold=_env_float(
                env, "SCORE_ALERT_THRESHOLD", default=75.0,
                minimum=0.0, maximum=100.0,
            ),
            min_coverage_percent=_env_float(
                env, "SCORE_MIN_COVERAGE_PERCENT", default=70.0,
                minimum=0.0, maximum=100.0,
            ),
            min_option_contracts=_env_int(
                env, "SCORE_MIN_OPTION_CONTRACTS", default=5, minimum=1, maximum=50
            ),
        ),
        options=OptionsConfig(
            strike_offsets=strike_offsets,
            max_spread_percent=_env_float(
                env, "OPTION_MAX_SPREAD_PERCENT", default=5.0,
                minimum=0.1, maximum=50.0,
            ),
            min_bid_qty=_env_int(
                env, "OPTION_MIN_BID_QTY", default=130, minimum=0, maximum=1000000
            ),
            min_volume=_env_int(
                env, "OPTION_MIN_VOLUME", default=1000, minimum=0, maximum=100000000
            ),
            min_oi=_env_float(
                env, "OPTION_MIN_OI", default=10000.0,
                minimum=0.0, maximum=1000000000.0,
            ),
            min_premium=_env_float(
                env, "OPTION_MIN_PREMIUM", default=5.0,
                minimum=0.0, maximum=100000.0,
            ),
            max_quote_age_seconds=_env_float(
                env, "OPTION_MAX_QUOTE_AGE_SECONDS", default=10.0,
                minimum=1.0, maximum=300.0,
            ),
            expiry_day_cutoff=expiry_cutoff,
            min_minutes_to_close=_env_int(
                env, "OPTION_MIN_MINUTES_TO_CLOSE", default=15, minimum=0, maximum=120
            ),
            min_abs_delta=min_abs_delta,
            max_abs_delta=max_abs_delta,
            require_premium_confirmation=_env_str(
                env, "OPTION_REQUIRE_PREMIUM_CONFIRMATION", "false"
            ).lower() in {"1", "true", "yes"},
        ),
        risk=RiskConfig(
            last_entry_time=last_entry_time,
            required_segment=_env_str(env, "RISK_REQUIRED_SEGMENT", "NSE_FO"),
            lots=_env_int(env, "RISK_LOTS", default=1, minimum=1, maximum=100),
            target_r_multiple=_env_float(
                env, "RISK_TARGET_R_MULTIPLE", default=2.0,
                minimum=0.5, maximum=10.0,
            ),
            min_reward_risk=_env_float(
                env, "RISK_MIN_REWARD_RISK", default=1.3,
                minimum=0.5, maximum=10.0,
            ),
            max_loss_per_trade=_env_float(
                env, "RISK_MAX_LOSS_PER_TRADE", default=5000.0,
                minimum=1.0, maximum=10000000.0,
            ),
            brokerage_per_order=_env_float(
                env, "RISK_BROKERAGE_PER_ORDER", default=20.0,
                minimum=0.0, maximum=10000.0,
            ),
            fees_percent=_env_float(
                env, "RISK_FEES_PERCENT", default=0.1, minimum=0.0, maximum=5.0,
            ),
            slippage_points=_env_float(
                env, "RISK_SLIPPAGE_POINTS", default=0.5,
                minimum=0.0, maximum=100.0,
            ),
            max_spot_drift_points=_env_float(
                env, "RISK_MAX_SPOT_DRIFT_POINTS", default=25.0,
                minimum=0.1, maximum=1000.0,
            ),
        ),
        store=StoreConfig(
            event_retention_days=event_retention_days,
            signal_retention_days=signal_retention_days,
        ),
        market=MarketConfig(
            status_exchange=status_exchange,
            poll_seconds=_env_float(
                env, "MARKET_STATUS_POLL_SECONDS", default=30.0,
                minimum=5.0, maximum=600.0,
            ),
        ),
        notify=NotifyConfig(
            lifecycle_notices=_env_str(env, "TELEGRAM_LIFECYCLE_NOTICES", "true").lower()
            in {"1", "true", "yes"},
            send_enabled=_env_str(env, "TELEGRAM_SEND_ENABLED", "true").lower()
            in {"1", "true", "yes"},
            max_alert_age_seconds=_env_float(
                env, "TELEGRAM_MAX_ALERT_AGE_SECONDS", default=600.0,
                minimum=10.0, maximum=86400.0,
            ),
            max_attempts=_env_int(
                env, "TELEGRAM_MAX_ATTEMPTS", default=8, minimum=1, maximum=100
            ),
            retry_base_seconds=retry_base,
            retry_max_seconds=retry_max,
            request_timeout_seconds=_env_float(
                env, "TELEGRAM_REQUEST_TIMEOUT_SECONDS", default=10.0,
                minimum=1.0, maximum=120.0,
            ),
        ),
        opportunity=OpportunityConfig(
            close_time=opportunity_close_time,
            max_price_age_seconds=_env_float(
                env, "OPPORTUNITY_MAX_PRICE_AGE_SECONDS", default=30.0,
                minimum=1.0, maximum=600.0,
            ),
        ),

        database_path=_env_str(env, "OPERATIONAL_DB_PATH", "operational.sqlite3"),
        log_level=log_level,
        log_dir=_env_str(env, "LOG_DIR", "logs"),
        diagnostics_enabled=_env_str(env, "DIAGNOSTIC_MESSAGES_ENABLED", "false")
        .lower()
        in {"1", "true", "yes"},
    )
