"""The shadow report keeps missing outcomes distinct from real wins and losses."""
from __future__ import annotations
import pathlib
import sqlite3
import sys
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "scripts"))
import vx_shadow_report as report  # noqa: E402
def make_db(path):
    conn = sqlite3.connect(path)
    conn.executescript("""
        CREATE TABLE vx_signals (vx_signal_id TEXT PRIMARY KEY, module TEXT, disposition TEXT, opportunity_id TEXT);
        CREATE TABLE opportunities (opportunity_id TEXT PRIMARY KEY, status TEXT);
        CREATE TABLE vx_shadow_labels (vx_signal_id TEXT PRIMARY KEY, ema50_conflict INT, farside_weak_bull INT,
            expiry_day INT, expiry_day_inferred INT, note TEXT);
    """)
    # id, module, disposition, opportunity status (None = no linked row), A, E, G, note
    rows = [
        ("w1", "CONTINUE", "ALERTED", "TARGET_HIT", 1, 0, 0, None),
        ("w2", "CONTINUE", "ALERTED", "TARGET_HIT", 0, 1, 0, None),
        ("l1", "CONTINUE", "ALERTED", "STOP_LOSS_HIT", 1, 0, 1, None),
        ("t1", "CONTINUE", "ALERTED", "CLOSED_BY_TIME", 1, 0, 0, None),
        ("m1", "CONTINUE", "ALERTED", "MANUAL_REVIEW", 0, 0, 0, None),
        ("a1", "CONTINUE", "ALERTED", "ACTIVE", 1, 0, 0, None),
        ("n1", "CONTINUE", "ALERTED", None, 1, 0, 0, "INSUFFICIENT_HISTORY"),  # alerted, no opportunity row
        ("b1", "CONTINUE", "RISK_BLOCKED", None, 1, 1, 1, None),
        ("s1", "CONTINUE", "SKIPPED_ACTIVE", None, 1, 0, 0, None),
        ("x1", "CONTINUE", "EXPIRED", None, 0, 0, 0, None),
        ("r1", "REJECT", "ALERTED", "TARGET_HIT", 1, 1, 1, None),  # REJECT module is never reported
    ]
    for sid, module, disp, status, a, e, g, note in rows:
        opp = f"opp-{sid}" if status else None
        conn.execute("INSERT INTO vx_signals VALUES (?,?,?,?)", (sid, module, disp, opp))
        if status:
            conn.execute("INSERT INTO opportunities VALUES (?,?)", (opp, status))
        conn.execute("INSERT INTO vx_shadow_labels VALUES (?,?,?,?,?,?)", (sid, a, e, g, g, note))
    conn.execute("INSERT INTO vx_signals VALUES ('unlab','CONTINUE','ALERTED',NULL)")  # before deploy: no labels
    conn.commit()
    conn.close()
def test_dispositions_and_outcomes_are_kept_apart(tmp_path):
    path = str(tmp_path / "t.sqlite3")
    make_db(path)
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    result = report.collect(conn)
    everything = result["(all labelled)"]
    assert everything == dict(n_all=10, alerted=7, risk_blk=1, skipped=1, other=1,
                              win=2, loss=1, timed=1, review=1, open_=1, no_opp=1)
    flagged_a = result["A ema50_conflict"]
    assert flagged_a == dict(n_all=7, alerted=5, risk_blk=1, skipped=1, other=0,
                             win=1, loss=1, timed=1, review=0, open_=1, no_opp=1)
    assert result["E farside_weak_bull"]["n_all"] == 2 and result["E farside_weak_bull"]["risk_blk"] == 1
    assert result["G expiry_day"]["win"] == 0 and result["G expiry_day"]["loss"] == 1
def test_unknown_outcomes_never_count_as_losses_or_wins(tmp_path, capsys):
    path = str(tmp_path / "t.sqlite3")
    make_db(path)
    assert report.main(["--db", path]) == 0
    out = capsys.readouterr().out
    assert "without labels (before deploy): 1" in out
    assert "hit rate: 2/3 = 67% of completed win/loss" in out      # timed, review, open, no_opp excluded
    assert "no_opp" in out and "note INSUFFICIENT_HISTORY: 1" in out
def test_hit_rate_is_not_available_without_completed_outcomes():
    assert report.hit_rate(0, 0).startswith("n/a")
def test_report_opens_the_database_read_only(tmp_path):
    path = str(tmp_path / "t.sqlite3")
    make_db(path)
    before = pathlib.Path(path).read_bytes()
    report.main(["--db", path])
    assert pathlib.Path(path).read_bytes() == before
