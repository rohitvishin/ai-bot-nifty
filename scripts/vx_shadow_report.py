"""Read-only report on the log-only VX shadow labels versus what actually happened.
    docker compose exec engine python scripts/vx_shadow_report.py [--db PATH]
Opens the database read-only (no migration). Labels never influence trading; this is evidence gathering.

For each label (and for all labelled CONTINUE setups) it splits the flagged setups by disposition:
  all         every labelled CONTINUE setup carrying the flag
  alerted     an alert was raised (a real, monitored opportunity exists)
  risk_blk    RISK_BLOCKED (hypothetical trades: no outcome is ever recorded)
  skipped     SKIPPED_ACTIVE (another opportunity was open; no outcome recorded)
  other       DETECTED, VALIDATION_REJECTED or EXPIRED (no outcome recorded)
and, for the alerted ones only, the recorded outcome:
  win         opportunity closed TARGET_HIT
  loss        opportunity closed STOP_LOSS_HIT
  timed       CLOSED_BY_TIME (neither target nor stop; counted separately, not as a win or loss)
  review      MANUAL_REVIEW
  open        still ACTIVE (outcome not decided yet)
  no_opp      alerted but no opportunity row is linked (a data problem, never counted as a win or loss)
The hit rate is printed only over completed win/loss outcomes. Missing outcomes are never treated as losses.
"""
from __future__ import annotations
import argparse
import os
import sqlite3
LABELS = (
    ("A ema50_conflict", "l.ema50_conflict = 1"),
    ("E farside_weak_bull", "l.farside_weak_bull = 1"),
    ("G expiry_day", "l.expiry_day = 1"),
    ("G expiry_day_inferred", "l.expiry_day_inferred = 1"),
    ("(all labelled)", "1 = 1"),
)
QUERY = """
SELECT
  COUNT(*) AS n_all,
  COALESCE(SUM(s.disposition = 'ALERTED'), 0) AS alerted,
  COALESCE(SUM(s.disposition = 'RISK_BLOCKED'), 0) AS risk_blk,
  COALESCE(SUM(s.disposition = 'SKIPPED_ACTIVE'), 0) AS skipped,
  COALESCE(SUM(s.disposition NOT IN ('ALERTED','RISK_BLOCKED','SKIPPED_ACTIVE')), 0) AS other,
  COALESCE(SUM(s.disposition = 'ALERTED' AND o.status = 'TARGET_HIT'), 0) AS win,
  COALESCE(SUM(s.disposition = 'ALERTED' AND o.status = 'STOP_LOSS_HIT'), 0) AS loss,
  COALESCE(SUM(s.disposition = 'ALERTED' AND o.status = 'CLOSED_BY_TIME'), 0) AS timed,
  COALESCE(SUM(s.disposition = 'ALERTED' AND o.status = 'MANUAL_REVIEW'), 0) AS review,
  COALESCE(SUM(s.disposition = 'ALERTED' AND o.status = 'ACTIVE'), 0) AS open_,
  COALESCE(SUM(s.disposition = 'ALERTED' AND o.opportunity_id IS NULL), 0) AS no_opp
FROM vx_signals s
JOIN vx_shadow_labels l ON l.vx_signal_id = s.vx_signal_id
LEFT JOIN opportunities o ON o.opportunity_id = s.opportunity_id
WHERE s.module = 'CONTINUE' AND {cond}
"""
COLUMNS = ("n_all", "alerted", "risk_blk", "skipped", "other", "win", "loss", "timed", "review", "open_", "no_opp")
def hit_rate(win: int, loss: int) -> str:
    done = win + loss
    return "n/a (no completed win/loss)" if done == 0 else f"{win}/{done} = {100.0 * win / done:.0f}% of completed win/loss"
def collect(conn: sqlite3.Connection) -> dict[str, dict[str, int]]:
    out: dict[str, dict[str, int]] = {}
    for name, cond in LABELS:
        row = conn.execute(QUERY.format(cond=cond)).fetchone()
        out[name] = {key: int(row[key]) for key in COLUMNS}
    return out
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", default=os.environ.get("OPERATIONAL_DB_PATH", "operational.sqlite3"))
    args = parser.parse_args(argv)
    conn = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        total = conn.execute("SELECT COUNT(*) FROM vx_signals WHERE module = 'CONTINUE'").fetchone()[0]
        unlabelled = conn.execute(
            "SELECT COUNT(*) FROM vx_signals s WHERE s.module = 'CONTINUE' AND NOT EXISTS "
            "(SELECT 1 FROM vx_shadow_labels l WHERE l.vx_signal_id = s.vx_signal_id)"
        ).fetchone()[0]
        print(f"VX shadow labels, database {args.db}")
        print(f"  CONTINUE setups: {total}; labelled: {total - unlabelled}; without labels (before deploy): {unlabelled}")
        print(f"  {'label':24} " + " ".join(f"{c.rstrip('_'):>8}" for c in COLUMNS))
        results = collect(conn)
        for name, counts in results.items():
            print(f"  {name:24} " + " ".join(f"{counts[c]:8d}" for c in COLUMNS))
        print("  outcome columns (win..no_opp) cover ALERTED setups only; risk_blk/skipped/other have no recorded outcome")
        for name, counts in results.items():
            print(f"  {name:24} hit rate: {hit_rate(counts['win'], counts['loss'])}")
        for row in conn.execute(
            "SELECT note, COUNT(*) n FROM vx_shadow_labels WHERE note IS NOT NULL GROUP BY note ORDER BY note"
        ).fetchall():
            print(f"  note {row['note']}: {row['n']}")
    finally:
        conn.close()
    return 0
if __name__ == "__main__":
    raise SystemExit(main())
