#!/usr/bin/env python3
"""Run SQL against the DuckDB copy of the telemetry (data/sigen.duckdb).

The database is synced from the JSONL archives before each query (fast:
only new lines are read). Times are shown in Europe/Dublin.

Examples:
    python scripts/query.py "SELECT * FROM daily_solar ORDER BY day DESC LIMIT 7"
    python scripts/query.py --tables
    python scripts/query.py                    # just sync (what cron runs)
    python scripts/query.py --rebuild          # full rebuild, no query
    python scripts/query.py --csv out.csv "SELECT * FROM zappi"

Tables (raw, nested): inverter_telemetry, mode_change_events,
forecast_comparisons, forecast_solar_readings, solcast_readings,
zappi_telemetry, tapo_telemetry.
Views (tidy): inverter, mode_changes, zappi, tapo, daily_solar.
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from telemetry.duckdb_store import DEFAULT_DB_PATH, connect, sync  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("sql", nargs="?", help="SQL to run")
    parser.add_argument("--rebuild", action="store_true", help="force a full rebuild first")
    parser.add_argument("--no-refresh", action="store_true", help="query without syncing")
    parser.add_argument("--tables", action="store_true", help="list tables, views and row counts")
    parser.add_argument("--csv", metavar="PATH", help="write the result to a CSV file")
    parser.add_argument("--max-rows", type=int, default=50, help="rows to print (default 50)")
    args = parser.parse_args()

    started = time.monotonic()
    if args.rebuild or not args.no_refresh:
        action = sync(DEFAULT_DB_PATH, rebuild=args.rebuild)
        if sys.stderr.isatty() or action != "incremental":  # keep scheduled runs quiet
            print(f"[db {action} in {time.monotonic() - started:.1f}s]", file=sys.stderr)
    if not args.sql and not args.tables:  # sync only (used by the cron job)
        return 0
    con = connect(refresh=False)

    if args.tables:
        names = con.execute(
            "SELECT table_name, table_type FROM information_schema.tables "
            "WHERE table_name NOT LIKE '\\_%' ESCAPE '\\' ORDER BY table_type, table_name"
        ).fetchall()
        for name, kind in names:
            count = con.execute(f'SELECT count(*) FROM "{name}"').fetchone()[0]
            print(f"{kind:<10} {name:<26} {count:>8} rows")
        return 0

    rel = con.sql(args.sql)
    if rel is None:
        return 0
    if args.csv:
        rel.write_csv(args.csv)
        print(f"wrote {args.csv}", file=sys.stderr)
    else:
        rel.show(max_rows=args.max_rows)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
