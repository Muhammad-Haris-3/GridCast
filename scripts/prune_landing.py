"""Prune landing tables to reclaim storage.

The Neon free tier has a 1024 MB ceiling (512 MB until late 2026). What fills it
is the forecast register, which is append-only and not touched here: ~5 MB a day
with four models writing every hour. Pruning keeps landing from adding to that.

This script deletes old rows from the landing tables whose content has been
materialised into typed marts. It is safe to run because:

  * fct_weather_hour materialises ALL of lnd_om_vintage into typed columns.
    Once that table exists, the raw JSON payloads are dead weight.
  * The pipeline's insert-if-changed mechanism (landing.py) only looks at the
    current window when deciding what to write. Deleting old rows does not
    affect it.
  * The dbt staging models (stg_om_*) use DISTINCT ON, so they produce the
    same result with fewer rows — they just scan less.

Safety checks before any deletion:
  1. fct_weather_hour must exist and have rows.
  2. A dry-run mode (default) shows what would be deleted without touching data.
  3. Row counts and sizes are reported before and after.

Usage:
    # Dry run — show what would be deleted
    python scripts/prune_landing.py

    # Actually delete
    python scripts/prune_landing.py --execute

    # Keep more recent data (default: 7 days for vintage, 3 for forecast)
    python scripts/prune_landing.py --execute --vintage-keep-days 14
"""

from __future__ import annotations

import argparse
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from gridcast.db import connect, fetch_one  # noqa: E402
from gridcast.features import WEATHER_TRAILING_DAYS  # noqa: E402


def table_size(table: str) -> dict:
    """Return row count and byte size for a table."""
    row = fetch_one(
        f"""
        SELECT count(*) as row_count,
               pg_total_relation_size('{table}') as size_bytes,
               pg_size_pretty(pg_total_relation_size('{table}')) as size_pretty
        """
    )
    return row


def database_size() -> dict:
    """Return total database size."""
    return fetch_one(
        "SELECT pg_database_size(current_database()) as size_bytes, "
        "pg_size_pretty(pg_database_size(current_database())) as size_pretty"
    )


def mart_rows(mart: str) -> int | None:
    """Row count of a typed mart, or None if it does not exist yet."""
    try:
        row = fetch_one(f"SELECT count(*) as n FROM {mart}")
        return row["n"]
    except Exception:
        return None


def count_rows_to_delete(table: str, time_col: str, keep_days: int) -> dict:
    """Count rows older than keep_days and rows that would remain."""
    row = fetch_one(
        f"""
        SELECT
            count(*) FILTER (WHERE {time_col} < now() - interval '{keep_days} days')
                as delete_count,
            count(*) FILTER (WHERE {time_col} >= now() - interval '{keep_days} days') as keep_count,
            count(*) as total_count,
            pg_size_pretty(pg_total_relation_size('{table}')) as current_size,
            min({time_col}) as oldest,
            max({time_col}) as newest
        FROM {table}
        """
    )
    return row


def prune_table(
    table: str, time_col: str, keep_days: int, *, execute: bool, superseded: bool = False
) -> int:
    """Delete rows past the window, and optionally rows a newer fetch replaced.

    One DELETE in one transaction. It used to copy the kept rows aside, drop the
    table, and rebuild it from the committed DDL in a second transaction. On
    2026-12-20 the database was full, the rebuild failed after the drop had
    committed, and `lnd_ci_genmix` was gone: every pipeline and daily run failed
    for four days. The rows survived only in the parked copy.

    A DELETE returns no space to Neon, but autovacuum makes it reusable, and a
    table pruned daily by about what it gains stays the size it is.

    `superseded` is for tables whose only reader takes the latest row per key
    (`latest_landing_row`). The mix API revises its figures on nearly every
    fetch, so 1,440 periods were held as 46,891 rows.
    """
    if not execute:
        return 0

    with connect() as conn, conn.cursor() as cur:
        cur.execute(f"DELETE FROM {table} WHERE {time_col} < now() - interval '{keep_days} days'")
        deleted = cur.rowcount
        if superseded:
            cur.execute(
                f"DELETE FROM {table} old USING {table} newer "
                f"WHERE newer.{time_col} = old.{time_col} "
                "AND (newer.fetched_at_utc, newer.landing_id) "
                "> (old.fetched_at_utc, old.landing_id)"
            )
            deleted += cur.rowcount
    return deleted


# Tables whose superseded rows no model reads. lnd_ci_intensity is NOT one: its
# revision history feeds stg_ci_intensity and is the record of what was published.
LATEST_ROW_ONLY = {"landing.lnd_ci_genmix"}


def main():
    parser = argparse.ArgumentParser(description="Prune old landing rows to reclaim Neon storage.")
    parser.add_argument(
        "--execute",
        action="store_true",
        help="Actually delete rows. Without this flag, only shows what would happen.",
    )
    parser.add_argument(
        "--vintage-keep-days",
        type=int,
        default=7,
        help="Days of lnd_om_vintage to keep (default: 7). The full history is "
        "in fct_weather_hour; this window is for revision capture only.",
    )
    parser.add_argument(
        "--archive-keep-days",
        type=int,
        default=7,
        help="Days of lnd_om_archive to keep (default: 7).",
    )
    # lnd_om_forecast is no longer write-only. fct_weather_period_live is a view
    # over it, and issuing reads that view WEATHER_TRAILING_DAYS behind the
    # anchor for the wind ramp — so this retention is now a serving dependency
    # rather than housekeeping, and a value below the serving window would empty
    # the oldest part of every forecast read.
    #
    # Derived, and one day wider than the window rather than equal to it: equal
    # would leave the oldest rows of each read racing the prune that runs at
    # 04:00. The table holds three days of five locations at hourly grain, so
    # the extra day is a rounding error against the 512 MB ceiling.
    parser.add_argument(
        "--forecast-keep-days",
        type=int,
        default=WEATHER_TRAILING_DAYS + 1,
        help=f"Days of lnd_om_forecast to keep (default: {WEATHER_TRAILING_DAYS + 1}, "
        "one more than the serving trailing window). Forecasts older than this are "
        "superseded, but issuing reads this table at every run.",
    )
    parser.add_argument(
        "--demand-keep-days",
        type=int,
        default=30,
        help="Days of lnd_ex_demand to keep (default: 30). fct_demand_period "
        "holds every vintage typed, verified row-for-row against the raw table.",
    )
    parser.add_argument(
        "--genmix-keep-days",
        type=int,
        default=30,
        help="Days of lnd_ci_genmix to keep (default: 30). The wide mix is "
        "materialised incrementally, so a 14-day lookback window suffices.",
    )
    parser.add_argument(
        "--regional-keep-days",
        type=int,
        default=30,
        help="Days of lnd_ci_regional to keep (default: 30). Regional intensity "
        "is forecast-only and cannot be scored; old data is descriptive only.",
    )
    args = parser.parse_args()

    # -----------------------------------------------------------------------
    # Pre-flight
    # -----------------------------------------------------------------------
    # Refused rather than warned. Trimming lnd_om_forecast below the window
    # issuing reads does not fail here — it fails four hours later, in a job
    # that catches its own exception, as a challenger that quietly stops
    # forecasting. That failure has already cost this project three weeks once.
    if args.forecast_keep_days <= WEATHER_TRAILING_DAYS:
        print(
            f"REFUSING: --forecast-keep-days {args.forecast_keep_days} is not more "
            f"than the {WEATHER_TRAILING_DAYS}-day window issuing reads from "
            "lnd_om_forecast. Serving would lose the oldest part of every read."
        )
        return 1

    db = database_size()
    print(f"Database size: {db['size_pretty']}  ({db['size_bytes']:,} bytes)")
    print()

    # -----------------------------------------------------------------------
    # Plan
    # -----------------------------------------------------------------------
    # Each landing table names the typed mart that already holds its content.
    # A table is only pruned once its mart exists — the prerequisite is checked
    # per table rather than globally.
    #
    # Checking it globally was what deadlocked this: lnd_om_vintage needs
    # fct_weather_hour, fct_weather_hour needs ~30 MB to materialise into, and
    # there is no 30 MB free. One unmet prerequisite blocked every table,
    # including the two whose marts have existed since M3 and which between them
    # hold the space that would let the weather model build.
    targets = [
        ("landing.lnd_ci_genmix", "sp_start_utc", args.genmix_keep_days, "marts.fct_mix_wide"),
        ("landing.lnd_ex_demand", "sp_start_utc", args.demand_keep_days, "marts.fct_demand_period"),
        (
            "landing.lnd_om_vintage",
            "hour_start_utc",
            args.vintage_keep_days,
            "marts.fct_weather_hour",
        ),
        ("landing.lnd_om_archive", "hour_start_utc", args.archive_keep_days, None),
        ("landing.lnd_om_forecast", "hour_start_utc", args.forecast_keep_days, None),
        ("landing.lnd_ci_regional", "sp_start_utc", args.regional_keep_days, None),
    ]

    mode = "EXECUTE" if args.execute else "DRY RUN"
    print(f"Mode: {mode}")
    print("=" * 70)

    total_to_delete = 0
    results = []

    skipped = []
    for table, time_col, keep_days, required_mart in targets:
        if required_mart is not None:
            rows = mart_rows(required_mart)
            if not rows:
                print("")
                print(table)
                print(f"  SKIPPED — {required_mart} does not exist or is empty.")
                print("  Pruning without it would lose the data permanently.")
                skipped.append((table, required_mart))
                continue

        info = count_rows_to_delete(table, time_col, keep_days)
        size_info = table_size(table)
        results.append((table, time_col, keep_days, info, size_info))
        _ = required_mart

        print(f"\n{table}")
        print(f"  Current: {info['total_count']:>10,} rows   {info['current_size']}")
        print(f"  Oldest:  {info['oldest']}")
        print(f"  Newest:  {info['newest']}")
        print(f"  Keep:    {info['keep_count']:>10,} rows   (last {keep_days} days)")
        print(f"  Delete:  {info['delete_count']:>10,} rows")

        total_to_delete += info["delete_count"]

    print(f"\n{'=' * 70}")
    print(f"Total rows to delete: {total_to_delete:,}")

    if not args.execute:
        print("\nThis is a DRY RUN. No data was changed.")
        print("Run with --execute to perform the deletion.")
        return

    # -----------------------------------------------------------------------
    # Execute
    # -----------------------------------------------------------------------
    print("\nDeleting...")

    for table, time_col, keep_days, _info, _size_info in results:
        deleted = prune_table(
            table, time_col, keep_days, execute=True, superseded=table in LATEST_ROW_ONLY
        )
        print(f"  {table}: deleted {deleted:,} rows")

    # -----------------------------------------------------------------------
    # No VACUUM FULL: it needs as much free space as the table it rewrites,
    # which is what a database at its ceiling does not have.
    # -----------------------------------------------------------------------

    # -----------------------------------------------------------------------
    # Summary
    # -----------------------------------------------------------------------
    print()
    db_after = database_size()
    print(f"Database size: {db['size_pretty']} -> {db_after['size_pretty']}")
    print(f"Freed: {(db['size_bytes'] - db_after['size_bytes']) / 1024 / 1024:.1f} MB")


if __name__ == "__main__":
    # The return value is the exit code. main() returns None on the normal path,
    # which SystemExit treats as zero; the pre-flight refusal returns 1 and has
    # to reach the workflow step, or a prune that declined to run looks
    # identical to one that ran.
    raise SystemExit(main())
