"""Configuration loading and validation tests (Phase 0).

All tests use synthetic environment mappings; no live credentials are needed.
"""

from __future__ import annotations

import pytest

from config import (
    AppConfig,
    ConfigError,
    load_config,
    mask_secret,
    missing_required_keys,
)

VALID_ENV = {
    "UPSTOX_ACCESS_TOKEN": "test-upstox-token",
    "TELEGRAM_BOT_TOKEN": "test-telegram-token",
    "TELEGRAM_CHAT_ID": "123456789",
}


def test_missing_required_keys_reports_every_blank_or_absent_variable():
    env = {
        "UPSTOX_ACCESS_TOKEN": "",
        "TELEGRAM_BOT_TOKEN": "   ",
        # TELEGRAM_CHAT_ID absent entirely.
    }
    missing = missing_required_keys(env)
    assert set(missing) == {
        "UPSTOX_ACCESS_TOKEN",
        "TELEGRAM_BOT_TOKEN",
        "TELEGRAM_CHAT_ID",
    }


def test_load_config_fails_with_readable_error_when_required_vars_missing():
    with pytest.raises(ConfigError) as excinfo:
        load_config(env={})
    message = str(excinfo.value)
    assert "Missing required configuration variables" in message
    for key in ("UPSTOX_ACCESS_TOKEN", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"):
        assert key in message


def test_load_config_succeeds_with_required_vars_and_defaults():
    config = load_config(env=dict(VALID_ENV))
    assert isinstance(config, AppConfig)
    assert config.trading.timezone == "Asia/Kolkata"
    assert config.trading.market_open == "09:15"
    assert config.trading.market_close == "15:30"
    assert config.trading.max_daily_trades == 2
    assert config.trading.alert_score_threshold == 75
    assert config.diagnostics_enabled is False


def test_load_config_applies_optional_overrides():
    env = dict(VALID_ENV)
    env.update(
        {
            "TIMEZONE": "UTC",
            "MARKET_OPEN": "09:15",
            "MARKET_CLOSE": "15:30",
            "MAX_DAILY_TRADES": "1",
            "ALERT_SCORE_THRESHOLD": "60",
            "LOG_LEVEL": "DEBUG",
            "OPERATIONAL_DB_PATH": "custom.sqlite3",
            "DIAGNOSTIC_MESSAGES_ENABLED": "true",
        }
    )
    config = load_config(env=env)
    assert config.trading.timezone == "UTC"
    assert config.trading.max_daily_trades == 1
    assert config.trading.alert_score_threshold == 60
    assert config.log_level == "DEBUG"
    assert config.database_path == "custom.sqlite3"
    assert config.diagnostics_enabled is True


def test_invalid_integer_value_raises_readable_error():
    env = dict(VALID_ENV)
    env["MAX_DAILY_TRADES"] = "two"
    with pytest.raises(ConfigError, match="MAX_DAILY_TRADES"):
        load_config(env=env)


def test_out_of_range_integer_value_raises_readable_error():
    env = dict(VALID_ENV)
    env["ALERT_SCORE_THRESHOLD"] = "150"
    with pytest.raises(ConfigError, match="ALERT_SCORE_THRESHOLD"):
        load_config(env=env)


def test_invalid_market_time_format_raises_readable_error():
    env = dict(VALID_ENV)
    env["MARKET_OPEN"] = "9:15"
    with pytest.raises(ConfigError, match="MARKET_OPEN"):
        load_config(env=env)


def test_market_open_after_close_raises_error():
    env = dict(VALID_ENV)
    env["MARKET_OPEN"] = "15:30"
    env["MARKET_CLOSE"] = "09:15"
    with pytest.raises(ConfigError, match="earlier"):
        load_config(env=env)


def test_invalid_timezone_raises_error():
    env = dict(VALID_ENV)
    env["TIMEZONE"] = "Not/AZone"
    with pytest.raises(ConfigError, match="TIMEZONE"):
        load_config(env=env)


def test_invalid_log_level_raises_error():
    env = dict(VALID_ENV)
    env["LOG_LEVEL"] = "VERBOSE"
    with pytest.raises(ConfigError, match="LOG_LEVEL"):
        load_config(env=env)


def test_secret_values_never_appear_in_repr_or_summary():
    secret_token = "super-secret-upstox-token-value"
    env = dict(VALID_ENV)
    env["UPSTOX_ACCESS_TOKEN"] = secret_token
    env["TELEGRAM_BOT_TOKEN"] = "super-secret-telegram-token-value"
    config = load_config(env=env)

    assert secret_token not in repr(config)
    assert secret_token not in repr(config.upstox)
    assert "super-secret-telegram-token-value" not in repr(config.telegram)
    assert secret_token not in repr(config.startup_summary())
    serialized = repr(config) + repr(config.startup_summary())
    for secret in env.values():
        if secret.startswith("super-secret"):
            assert secret not in serialized


def test_mask_secret_never_returns_the_value():
    assert mask_secret("abcdef123456") == "<redacted>"
    assert mask_secret("") == "<empty>"


def test_monitoring_defaults_applied():
    config = load_config(env=dict(VALID_ENV))
    assert config.monitoring.index_name == "NIFTY 50"
    assert config.monitoring.strike_span == 15
    assert config.startup_summary()["strike_span"] == 15


def test_monitoring_overrides_and_validation():
    env = dict(VALID_ENV)
    env["NIFTY_INDEX_NAME"] = "NIFTY 50"
    env["MONITOR_STRIKE_SPAN"] = "10"
    config = load_config(env=env)
    assert config.monitoring.strike_span == 10

    bad = dict(VALID_ENV)
    bad["MONITOR_STRIKE_SPAN"] = "0"
    with pytest.raises(ConfigError, match="MONITOR_STRIKE_SPAN"):
        load_config(env=bad)


def test_feed_defaults_and_overrides():
    config = load_config(env=dict(VALID_ENV))
    feed = config.feed
    assert feed.mode == "full"
    assert feed.stale_after_seconds == 15
    assert feed.chunk_size == 500
    assert feed.reconnect_base_seconds == 1.0
    assert feed.reconnect_max_attempts == 10
    assert config.startup_summary()["feed_mode"] == "full"

    env = dict(VALID_ENV)
    env.update(
        {
            "FEED_MODE": "ltpc",
            "STALE_FEED_SECONDS": "30",
            "FEED_CHUNK_SIZE": "250",
            "FEED_RECONNECT_BASE_SECONDS": "0.5",
            "FEED_RECONNECT_MAX_ATTEMPTS": "4",
        }
    )
    config = load_config(env=env)
    assert config.feed.mode == "ltpc"
    assert config.feed.stale_after_seconds == 30
    assert config.feed.chunk_size == 250
    assert config.feed.reconnect_base_seconds == 0.5
    assert config.feed.reconnect_max_attempts == 4


def test_feed_validation_rejects_bad_mode_floats_and_ranges():
    bad_mode = dict(VALID_ENV)
    bad_mode["FEED_MODE"] = "full_d30"
    with pytest.raises(ConfigError, match="FEED_MODE"):
        load_config(env=bad_mode)

    bad_stale = dict(VALID_ENV)
    bad_stale["STALE_FEED_SECONDS"] = "0"
    with pytest.raises(ConfigError, match="STALE_FEED_SECONDS"):
        load_config(env=bad_stale)

    bad_float = dict(VALID_ENV)
    bad_float["FEED_RECONNECT_BASE_SECONDS"] = "fast"
    with pytest.raises(ConfigError, match="FEED_RECONNECT_BASE_SECONDS"):
        load_config(env=bad_float)


def test_data_quality_defaults_overrides_and_validation():
    config = load_config(env=dict(VALID_ENV))
    assert config.data_quality.warmup_minutes == 60
    assert config.data_quality.gap_window_minutes == 15
    assert config.startup_summary()["warmup_minutes"] == 60

    env = dict(VALID_ENV)
    env["CANDLE_WARMUP_MINUTES"] = "30"
    env["CANDLE_GAP_WINDOW_MINUTES"] = "10"
    config = load_config(env=env)
    assert config.data_quality.warmup_minutes == 30
    assert config.data_quality.gap_window_minutes == 10

    bad = dict(VALID_ENV)
    bad["CANDLE_GAP_WINDOW_MINUTES"] = "0"
    with pytest.raises(ConfigError, match="CANDLE_GAP_WINDOW_MINUTES"):
        load_config(env=bad)


def test_regime_defaults_overrides_and_validation():
    config = load_config(env=dict(VALID_ENV))
    regime = config.regime
    assert regime.min_candles == 30
    assert regime.trend_consistency == 0.6
    assert regime.trend_atr_multiple == 1.5
    assert regime.ranging_atr_multiple == 0.8
    assert regime.volatility_expansion_threshold == 1.5
    assert regime.volatility_immediate_threshold == 2.0
    assert regime.whipsaw_alternation == 0.6
    assert regime.confirm_cycles == 2
    assert config.startup_summary()["regime_min_candles"] == 30

    env = dict(VALID_ENV)
    env.update(
        {
            "REGIME_MIN_CANDLES": "40",
            "REGIME_TREND_CONSISTENCY": "0.65",
            "REGIME_CONFIRM_CYCLES": "3",
        }
    )
    config = load_config(env=env)
    assert config.regime.min_candles == 40
    assert config.regime.trend_consistency == 0.65
    assert config.regime.confirm_cycles == 3

    bad_consistency = dict(VALID_ENV)
    bad_consistency["REGIME_TREND_CONSISTENCY"] = "0.1"
    with pytest.raises(ConfigError, match="REGIME_TREND_CONSISTENCY"):
        load_config(env=bad_consistency)

    bad_cycles = dict(VALID_ENV)
    bad_cycles["REGIME_CONFIRM_CYCLES"] = "0"
    with pytest.raises(ConfigError, match="REGIME_CONFIRM_CYCLES"):
        load_config(env=bad_cycles)


def test_regime_thresholds_bridge_from_typed_config():
    from dataclasses import asdict

    from intelligence.market_regime import RegimeThresholds, thresholds_from_config

    class Holder:
        def __init__(self, regime_config):
            self.regime = regime_config

    config = load_config(env=dict(VALID_ENV))
    bridged = thresholds_from_config(Holder(config.regime))
    expected = RegimeThresholds(**asdict(config.regime))
    assert bridged == expected


def test_setup_defaults_overrides_and_validation():
    config = load_config(env=dict(VALID_ENV))
    setup = config.setup
    assert setup.lookback_candles == 20
    assert setup.breakout_buffer_points == 10.0
    assert setup.retest_tolerance_points == 10.0
    assert setup.max_retest_candles == 5
    assert setup.expiry_minutes == 45
    assert setup.rejection_buffer_points == 5.0
    assert setup.confirm_candles == 1
    assert setup.min_oi_contracts == 5
    assert config.startup_summary()["setup_expiry_minutes"] == 45

    env = dict(VALID_ENV)
    env.update(
        {
            "SETUP_LOOKBACK_CANDLES": "15",
            "SETUP_EXPIRY_MINUTES": "30",
            "SETUP_MIN_OI_CONTRACTS": "8",
        }
    )
    config = load_config(env=env)
    assert config.setup.lookback_candles == 15
    assert config.setup.expiry_minutes == 30
    assert config.setup.min_oi_contracts == 8

    bad = dict(VALID_ENV)
    bad["SETUP_CONFIRM_CANDLES"] = "4"
    with pytest.raises(ConfigError, match="SETUP_CONFIRM_CANDLES"):
        load_config(env=bad)

    bad_buffer = dict(VALID_ENV)
    bad_buffer["SETUP_BREAKOUT_BUFFER_POINTS"] = "0.01"
    with pytest.raises(ConfigError, match="SETUP_BREAKOUT_BUFFER_POINTS"):
        load_config(env=bad_buffer)


def test_scoring_defaults_overrides_and_validation():
    config = load_config(env=dict(VALID_ENV))
    scoring = config.scoring
    assert scoring.weight_structure == 25.0
    assert scoring.weight_setup == 20.0
    assert scoring.weight_momentum == 15.0
    assert scoring.weight_option_premium == 15.0
    assert scoring.weight_vwap == 10.0
    assert scoring.weight_participation == 10.0
    assert scoring.weight_volatility == 5.0
    assert scoring.alert_threshold == 75.0
    assert scoring.min_coverage_percent == 70.0
    assert scoring.min_option_contracts == 5
    assert config.startup_summary()["score_alert_threshold"] == 75.0

    env = dict(VALID_ENV)
    env.update(
        {
            "SCORE_WEIGHT_STRUCTURE": "30.0",
            "SCORE_WEIGHT_MOMENTUM": "10.0",
            "SCORE_ALERT_THRESHOLD": "60.0",
            "SCORE_MIN_OPTION_CONTRACTS": "8",
        }
    )
    config = load_config(env=env)
    assert config.scoring.weight_structure == 30.0
    assert config.scoring.weight_momentum == 10.0
    assert config.scoring.alert_threshold == 60.0
    assert config.scoring.min_option_contracts == 8

    bad = dict(VALID_ENV)
    bad["SCORE_ALERT_THRESHOLD"] = "150.0"
    with pytest.raises(ConfigError, match="SCORE_ALERT_THRESHOLD"):
        load_config(env=bad)

    bad_weight = dict(VALID_ENV)
    bad_weight["SCORE_WEIGHT_STRUCTURE"] = "-1.0"
    with pytest.raises(ConfigError, match="SCORE_WEIGHT_STRUCTURE"):
        load_config(env=bad_weight)


def test_option_settings_defaults_overrides_and_validation():
    config = load_config(env=dict(VALID_ENV))
    options = config.options
    assert options.strike_offsets == (0, 1)
    assert options.max_spread_percent == 5.0
    assert options.min_bid_qty == 130
    assert options.min_volume == 1000
    assert options.min_oi == 10000.0
    assert options.min_premium == 5.0
    assert options.max_quote_age_seconds == 10.0
    assert options.expiry_day_cutoff == "14:30"
    assert options.min_minutes_to_close == 15
    assert options.min_abs_delta == 0.25 and options.max_abs_delta == 0.75
    assert options.require_premium_confirmation is False
    assert config.startup_summary()["option_strike_offsets"] == [0, 1]

    env = dict(VALID_ENV)
    env.update(
        {
            "OPTION_STRIKE_OFFSETS": "-1, 0, 1, 1",
            "OPTION_MAX_SPREAD_PERCENT": "3.5",
            "OPTION_REQUIRE_PREMIUM_CONFIRMATION": "true",
            "OPTION_EXPIRY_DAY_CUTOFF": "13:45",
        }
    )
    config = load_config(env=env)
    assert config.options.strike_offsets == (-1, 0, 1)  # de-duplicated, ordered
    assert config.options.max_spread_percent == 3.5
    assert config.options.require_premium_confirmation is True
    assert config.options.expiry_day_cutoff == "13:45"

    for key, value in (
        ("OPTION_STRIKE_OFFSETS", "a,b"),
        ("OPTION_STRIKE_OFFSETS", "99"),
        ("OPTION_STRIKE_OFFSETS", " , "),
        ("OPTION_EXPIRY_DAY_CUTOFF", "2:30pm"),
        ("OPTION_MAX_SPREAD_PERCENT", "0"),
    ):
        bad = dict(VALID_ENV)
        bad[key] = value
        with pytest.raises(ConfigError, match=key):
            load_config(env=bad)

    bad_delta = dict(VALID_ENV)
    bad_delta["OPTION_MIN_ABS_DELTA"] = "0.8"
    bad_delta["OPTION_MAX_ABS_DELTA"] = "0.5"
    with pytest.raises(ConfigError, match="OPTION_MIN_ABS_DELTA"):
        load_config(env=bad_delta)


def test_risk_defaults_overrides_and_validation():
    config = load_config(env=dict(VALID_ENV))
    risk = config.risk
    assert risk.last_entry_time == "15:00"
    assert risk.required_segment == "NSE_FO"
    assert risk.lots == 1
    assert risk.target_r_multiple == 2.0
    assert risk.min_reward_risk == 1.3
    assert risk.max_loss_per_trade == 5000.0
    assert risk.brokerage_per_order == 20.0
    assert risk.fees_percent == 0.1
    assert risk.slippage_points == 0.5
    assert risk.max_spot_drift_points == 25.0
    assert config.startup_summary()["risk_min_reward_risk"] == 1.3

    env = dict(VALID_ENV)
    env.update(
        {
            "RISK_LAST_ENTRY_TIME": "14:45",
            "RISK_LOTS": "2",
            "RISK_MIN_REWARD_RISK": "1.8",
            "RISK_MAX_LOSS_PER_TRADE": "3000",
        }
    )
    config = load_config(env=env)
    assert config.risk.last_entry_time == "14:45"
    assert config.risk.lots == 2
    assert config.risk.min_reward_risk == 1.8
    assert config.risk.max_loss_per_trade == 3000.0

    for key, value in (
        ("RISK_LAST_ENTRY_TIME", "3pm"),
        ("RISK_LAST_ENTRY_TIME", "09:00"),
        ("RISK_LAST_ENTRY_TIME", "16:00"),
        ("RISK_LOTS", "0"),
        ("RISK_MAX_LOSS_PER_TRADE", "0"),
        ("RISK_FEES_PERCENT", "-1"),
    ):
        bad = dict(VALID_ENV)
        bad[key] = value
        with pytest.raises(ConfigError, match=key):
            load_config(env=bad)


def test_store_retention_defaults_overrides_and_validation():
    config = load_config(env=dict(VALID_ENV))
    assert config.store.event_retention_days == 30
    assert config.store.signal_retention_days == 365
    assert config.startup_summary()["store_event_retention_days"] == 30

    env = dict(VALID_ENV)
    env.update({"STORE_EVENT_RETENTION_DAYS": "14", "STORE_SIGNAL_RETENTION_DAYS": "90"})
    config = load_config(env=env)
    assert (config.store.event_retention_days, config.store.signal_retention_days) == (14, 90)

    for key, value in (
        ("STORE_EVENT_RETENTION_DAYS", "0"),
        ("STORE_SIGNAL_RETENTION_DAYS", "abc"),
    ):
        bad = dict(VALID_ENV)
        bad[key] = value
        with pytest.raises(ConfigError, match=key):
            load_config(env=bad)

    shorter = dict(VALID_ENV)
    shorter.update({"STORE_EVENT_RETENTION_DAYS": "60", "STORE_SIGNAL_RETENTION_DAYS": "30"})
    with pytest.raises(ConfigError, match="STORE_SIGNAL_RETENTION_DAYS"):
        load_config(env=shorter)


def test_notify_and_opportunity_defaults_overrides_and_validation():
    config = load_config(env=dict(VALID_ENV))
    notify = config.notify
    assert notify.send_enabled is True
    assert notify.max_alert_age_seconds == 600.0 and notify.max_attempts == 8
    assert (notify.retry_base_seconds, notify.retry_max_seconds) == (5.0, 120.0)
    assert notify.request_timeout_seconds == 10.0
    assert config.opportunity.close_time == "15:30"
    assert config.opportunity.max_price_age_seconds == 30.0
    summary = config.startup_summary()
    assert summary["telegram_send_enabled"] is True
    assert summary["opportunity_close_time"] == "15:30"

    env = dict(VALID_ENV)
    env.update(
        {
            "TELEGRAM_SEND_ENABLED": "false",
            "TELEGRAM_MAX_ATTEMPTS": "3",
            "TELEGRAM_RETRY_BASE_SECONDS": "2",
            "TELEGRAM_RETRY_MAX_SECONDS": "30",
            "OPPORTUNITY_CLOSE_TIME": "15:15",
            "OPPORTUNITY_MAX_PRICE_AGE_SECONDS": "10",
        }
    )
    config = load_config(env=env)
    assert config.notify.send_enabled is False and config.notify.max_attempts == 3
    assert config.opportunity.close_time == "15:15"
    assert config.opportunity.max_price_age_seconds == 10.0

    for key, value in (
        ("OPPORTUNITY_CLOSE_TIME", "3:30pm"),
        ("OPPORTUNITY_CLOSE_TIME", "09:00"),
        ("OPPORTUNITY_CLOSE_TIME", "16:00"),
        ("TELEGRAM_MAX_ATTEMPTS", "0"),
        ("TELEGRAM_MAX_ALERT_AGE_SECONDS", "1"),
        ("OPPORTUNITY_MAX_PRICE_AGE_SECONDS", "0"),
    ):
        bad = dict(VALID_ENV)
        bad[key] = value
        with pytest.raises(ConfigError, match=key):
            load_config(env=bad)

    inverted = dict(VALID_ENV)
    inverted.update({"TELEGRAM_RETRY_BASE_SECONDS": "60", "TELEGRAM_RETRY_MAX_SECONDS": "10"})
    with pytest.raises(ConfigError, match="TELEGRAM_RETRY_MAX_SECONDS"):
        load_config(env=inverted)


def test_feed_pause_window_defaults_off_and_accepts_overnight_window():
    config = load_config(env=dict(VALID_ENV))
    assert config.feed.pause_window is None
    assert config.startup_summary()["feed_pause_window"] == "off"
    env = dict(VALID_ENV, FEED_PAUSE_START="20:00", FEED_PAUSE_END="08:00")
    config = load_config(env=env)
    assert config.feed.pause_window == ("20:00", "08:00")
    assert config.startup_summary()["feed_pause_window"] == "20:00-08:00"


@pytest.mark.parametrize(
    "overrides, message",
    [
        ({"FEED_PAUSE_START": "20:00"}, "must be set together"),
        ({"FEED_PAUSE_END": "08:00"}, "must be set together"),
        ({"FEED_PAUSE_START": "8pm", "FEED_PAUSE_END": "08:00"}, "FEED_PAUSE_START"),
        ({"FEED_PAUSE_START": "08:00", "FEED_PAUSE_END": "08:00"}, "must differ"),
        ({"FEED_PAUSE_START": "20:00", "FEED_PAUSE_END": "10:00"}, "overlap trading hours"),
    ],
)
def test_feed_pause_window_validation(overrides, message):
    with pytest.raises(ConfigError, match=message):
        load_config(env=dict(VALID_ENV, **overrides))


def test_underlying_defaults_to_nifty_index():
    config = load_config(env=dict(VALID_ENV))
    assert config.monitoring.underlying_type == "index"
    assert config.monitoring.index_name == "NIFTY 50"
    assert config.startup_summary()["underlying_type"] == "index"


def test_underlying_symbol_overrides_legacy_index_name():
    env = dict(VALID_ENV, UNDERLYING_TYPE="Equity", UNDERLYING_SYMBOL="SUNPHARMA",
               NIFTY_INDEX_NAME="NIFTY 50")
    config = load_config(env=env)
    assert config.monitoring.underlying_type == "equity"
    assert config.monitoring.index_name == "SUNPHARMA"


def test_legacy_index_name_still_used_when_symbol_unset():
    env = dict(VALID_ENV, NIFTY_INDEX_NAME="NIFTY BANK")
    assert load_config(env=env).monitoring.index_name == "NIFTY BANK"


def test_equity_underlying_requires_a_symbol():
    with pytest.raises(ConfigError, match="UNDERLYING_SYMBOL"):
        load_config(env=dict(VALID_ENV, UNDERLYING_TYPE="equity"))


def test_invalid_underlying_type_rejected():
    with pytest.raises(ConfigError, match="UNDERLYING_TYPE"):
        load_config(env=dict(VALID_ENV, UNDERLYING_TYPE="futures"))


def test_min_days_to_expiry_default_override_and_bounds():
    assert load_config(env=dict(VALID_ENV)).monitoring.min_days_to_expiry == 0
    config = load_config(env=dict(VALID_ENV, OPTION_MIN_DAYS_TO_EXPIRY="4"))
    assert config.monitoring.min_days_to_expiry == 4
    with pytest.raises(ConfigError, match="OPTION_MIN_DAYS_TO_EXPIRY"):
        load_config(env=dict(VALID_ENV, OPTION_MIN_DAYS_TO_EXPIRY="-1"))


def test_display_name_keeps_nifty_label_and_uses_symbol_otherwise():
    assert load_config(env=dict(VALID_ENV)).monitoring.display_name == "NIFTY"
    env = dict(VALID_ENV, UNDERLYING_TYPE="equity", UNDERLYING_SYMBOL="sunpharma")
    assert load_config(env=env).monitoring.display_name == "SUNPHARMA"
    assert load_config(env=dict(VALID_ENV, UNDERLYING_SYMBOL="Nifty Bank")).monitoring.display_name == "NIFTY BANK"


def test_monitor_settings_carry_underlying_label():
    from signals.opportunity_monitor import monitor_settings_from_config
    env = dict(VALID_ENV, UNDERLYING_TYPE="equity", UNDERLYING_SYMBOL="SUNPHARMA")
    assert monitor_settings_from_config(load_config(env=env)).underlying == "SUNPHARMA"


def test_point_thresholds_accept_stock_sized_values():
    env = dict(VALID_ENV, SETUP_BREAKOUT_BUFFER_POINTS="0.65",
               SETUP_RETEST_TOLERANCE_POINTS="0.65",
               SETUP_REJECTION_BUFFER_POINTS="0.33",
               RISK_MAX_SPOT_DRIFT_POINTS="1.6")
    config = load_config(env=env)
    assert config.setup.breakout_buffer_points == 0.65
    assert config.setup.rejection_buffer_points == 0.33
    assert config.risk.max_spot_drift_points == 1.6
