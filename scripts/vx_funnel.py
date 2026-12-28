"""Print the VX lifecycle counters and the day's detected setups (read-only report).

    docker compose exec engine python scripts/vx_funnel.py [--date YYYY-MM-DD]

Counters are kept separately: setups detected, rejected by validation, blocked by risk controls,
skipped because an opportunity was already active, expired, alerted, Telegram alerts delivered,
manually executed trades (only if you logged them) and target/stop outcomes.
Opening the store applies the additive schema migration (with a .bak copy) if it is still older.
"""
from __future__ import annotations

import argparse
import datetime as dt
import os
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from data.operational_store import OperationalStore  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", default=os.environ.get("OPERATIONAL_DB_PATH", "operational.sqlite3"))
    parser.add_argument("--date", type=dt.date.fromisoformat, default=None, help="limit to one trading date")
    args = parser.parse_args(argv)
    store = OperationalStore(args.db)
    try:
        funnel = store.vx_funnel(args.date)
        print(f"VX funnel ({args.date.isoformat() if args.date else 'all dates'}), database {args.db}")
        for key in ("detected", "pending", "validation_rejected", "risk_blocked", "skipped_active", "expired",
                    "alerted", "alerts_sent", "manual_executions"):
            print(f"  {key:20} {funnel[key]}")
        print(f"  {'opportunity_outcomes':20} {funnel['opportunity_outcomes'] or '{}'}")
        if args.date:
            for row in store.vx_signals_for_date(args.date):
                reason = (row["disposition_reason"] or "")[:90]
                print(f"  {row['detected_at'][11:19]} {row['module']:8} {row['direction']:7} "
                      f"{row['disposition']:20} {row['vx_signal_id']}  {reason}")
    finally:
        store.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
