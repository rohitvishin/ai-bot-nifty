"""Container health probe.

The runtime rewrites <LOG_DIR>/heartbeat on every 5-second main-loop cycle.
This probe exits 0 only if that file exists and is recent, which proves the
process is alive and its loop is still running (not merely that a PID
exists). It reads no secrets and makes no network calls.

Usage: python scripts/healthcheck.py [max_age_seconds]   (default 60)
"""

from __future__ import annotations

import os
import sys
import time


def heartbeat_path() -> str:
    return os.path.join(os.environ.get("LOG_DIR", "logs"), "heartbeat")


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    max_age = float(args[0]) if args else 60.0
    path = heartbeat_path()
    try:
        age = time.time() - os.path.getmtime(path)
    except OSError:
        print(f"unhealthy: no heartbeat file at {path}", file=sys.stderr)
        return 1
    if age > max_age:
        print(f"unhealthy: heartbeat is {age:.0f}s old (limit {max_age:g}s)", file=sys.stderr)
        return 1
    print(f"healthy: heartbeat {age:.0f}s old")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
