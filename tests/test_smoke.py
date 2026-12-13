"""Smoke tests (Phase 0): entry point wiring and package importability."""

from __future__ import annotations

import importlib

import main
from config import AppConfig, ConfigError, load_config

VALID_ENV = {
    "UPSTOX_ACCESS_TOKEN": "smoke-upstox-token",
    "TELEGRAM_BOT_TOKEN": "smoke-telegram-token",
    "TELEGRAM_CHAT_ID": "123456789",
}


def test_check_config_command_reports_missing_configuration_cleanly(monkeypatch):
    for key in list(VALID_ENV):
        monkeypatch.delenv(key, raising=False)
    code = main.check_config(env={})
    assert code == 2


def test_check_config_command_reports_valid_configuration(monkeypatch):
    code = main.check_config(env=dict(VALID_ENV))
    assert code == 0


def test_main_aborts_with_exit_code_2_on_missing_configuration(monkeypatch):
    for key in VALID_ENV:
        monkeypatch.delenv(key, raising=False)
    assert main.main(["--check-config"], env={}) == 2


def test_all_declared_packages_and_stubs_import():
    modules = [
        "broker",
        "broker.upstox_client",
        "broker.websocket_client",
        "broker.instruments",
        "data",
        "data.collector",
        "data.normalizer",
        "data.candle_builder",
        "data.data_quality",
        "data.operational_store",
        "features",
        "features.technical",
        "features.volatility",
        "features.option_chain",
        "intelligence",
        "intelligence.market_regime",
        "intelligence.breakout",
        "intelligence.failed_breakout",
        "intelligence.oi_unwinding",
        "intelligence.directional_engine",
        "intelligence.opportunity_scoring",
        "options",
        "options.contract_selector",
        "options.option_evaluator",
        "risk",
        "risk.risk_manager",
        "signals",
        "signals.signal_manager",
        "notifications",
        "notifications.telegram_bot",
    ]
    for name in modules:
        assert importlib.import_module(name) is not None


def test_runtime_path_contains_no_order_placement_api():
    """Phase 0/9 rule: no order-placement methods may exist in any module."""
    import inspect
    import pkgutil

    import broker
    import data
    import features
    import intelligence
    import notifications
    import options
    import risk
    import signals

    banned_fragments = ("place_order", "modify_order", "cancel_order")
    packages = [broker, data, features, intelligence, options, risk, signals, notifications]
    for package in packages:
        for module_info in pkgutil.walk_packages(
            package.__path__, prefix=f"{package.__name__}."
        ):
            module = importlib.import_module(module_info.name)
            for name, member in inspect.getmembers(module):
                assert not any(
                    fragment in name for fragment in banned_fragments
                ), f"forbidden order-API symbol {name!r} in {module_info.name}"
