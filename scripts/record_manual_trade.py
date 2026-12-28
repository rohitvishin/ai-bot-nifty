"""Optionally log a trade you executed BY HAND for an alerted opportunity.

    docker compose exec engine python scripts/record_manual_trade.py \
        --opportunity SIG-XXXX --action ENTRY --price 101.5 --quantity 65 --note "limit order"

This only writes a row to the local SQLite database. The engine is alert-only: it never places,
modifies or cancels a broker order, and this tool does not contact any broker either.
"""
from __future__ import annotations

import argparse
import datetime as dt
import os
import pathlib
import sys
from zoneinfo import ZoneInfo

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from data.operational_store import OperationalStore, StoreError  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", default=os.environ.get("OPERATIONAL_DB_PATH", "operational.sqlite3"))
    parser.add_argument("--opportunity", required=True, help="opportunity id from the alert (Signal ID)")
    parser.add_argument("--action", required=True, choices=("ENTRY", "EXIT"))
    parser.add_argument("--price", required=True, type=float, help="option premium you traded at")
    parser.add_argument("--quantity", type=int, default=None)
    parser.add_argument("--at", type=dt.datetime.fromisoformat, default=None, help="ISO time (default: now, IST)")
    parser.add_argument("--note", default=None)
    args = parser.parse_args(argv)
    when = args.at or dt.datetime.now(ZoneInfo("Asia/Kolkata"))
    if when.tzinfo is None:
        when = when.replace(tzinfo=ZoneInfo("Asia/Kolkata"))
    store = OperationalStore(args.db)
    try:
        row_id = store.record_manual_execution(args.opportunity, args.action, when, args.price, args.quantity, args.note)
    except StoreError as exc:
        print(f"not recorded: {exc}", file=sys.stderr)
        return 1
    finally:
        store.close()
    print(f"recorded manual {args.action} #{row_id} for {args.opportunity} at {args.price}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
