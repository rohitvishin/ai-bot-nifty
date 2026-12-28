"""Operator tools: funnel report and optional manual trade log (no broker access)."""
from __future__ import annotations
import datetime as dt
from data.operational_store import OperationalStore
from scripts import record_manual_trade, vx_funnel
from signals.signal_manager import SqliteSignalState
from test_vx_lifecycle import NOW, report


def seeded(tmp_path):
    path = str(tmp_path / "ops.sqlite3")
    store = OperationalStore(path)
    _, _, outcome = report(store, SqliteSignalState(store, 5))
    store.close()
    return path, outcome.opportunity_id


def test_funnel_report_prints_every_counter_and_the_days_setups(tmp_path, capsys):
    path, _ = seeded(tmp_path)
    assert vx_funnel.main(["--db", path, "--date", NOW.date().isoformat()]) == 0
    out = capsys.readouterr().out
    for word in ("detected", "pending", "validation_rejected", "risk_blocked", "skipped_active", "expired",
                 "alerted", "alerts_sent", "manual_executions", "opportunity_outcomes", "CONTINUE", "ALERTED"):
        assert word in out


def test_manual_trade_is_logged_and_unknown_opportunities_are_refused(tmp_path, capsys):
    path, oid = seeded(tmp_path)
    assert record_manual_trade.main(["--db", path, "--opportunity", oid, "--action", "ENTRY", "--price", "101.5",
                                     "--quantity", "65", "--at", "2026-12-14T10:31:00", "--note", "by hand"]) == 0
    assert "recorded manual ENTRY" in capsys.readouterr().out
    assert record_manual_trade.main(["--db", path, "--opportunity", "NOPE", "--action", "EXIT", "--price", "1"]) == 1
    store = OperationalStore(path)
    try:
        assert store.vx_funnel()["manual_executions"] == 1
    finally:
        store.close()


def test_tools_contain_no_broker_or_network_code():
    import ast, pathlib
    for module in (vx_funnel, record_manual_trade):
        tree = ast.parse(pathlib.Path(module.__file__).read_text())
        names = {a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
        names |= {n.module.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module}
        assert not names & {"requests", "broker", "socket", "urllib", "websocket", "websockets"}
