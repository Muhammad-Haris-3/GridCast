"""One-off: put landing.lnd_ci_genmix back after the prune of 2026-12-20.

The parked copy is written to genmix_keep.jsonl.gz first. The rest is a single
transaction: rebuild the table from the committed DDL, copy back the latest row
of each period (all any model reads), check the count, drop the parked copy.
"""

import gzip
import json
from pathlib import Path

from gridcast.db import connect

KEEP, TABLE = "landing.lnd_ci_genmix_keep", "landing.lnd_ci_genmix"
DDL = Path(__file__).resolve().parent.parent / "sql" / "002_landing.sql"

with connect() as conn, conn.cursor() as cur:
    cur.execute("SELECT to_regclass(%s) IS NULL AS gone", (TABLE,))
    if not cur.fetchone()["gone"]:
        raise SystemExit(f"{TABLE} exists; nothing to restore")
    cur.execute(f"SELECT to_jsonb(k)::text AS row FROM {KEEP} k ORDER BY landing_id")
    rows = [r["row"] for r in cur.fetchall()]
    with gzip.open("genmix_keep.jsonl.gz", "wt", encoding="utf-8") as f:
        f.writelines(row + "\n" for row in rows)
    periods = len({json.loads(row)["sp_start_utc"] for row in rows})
    print(f"backed up {len(rows):,} rows covering {periods:,} periods")

    cur.execute(DDL.read_text(encoding="utf-8"))
    cur.execute(
        f"INSERT INTO {TABLE} SELECT DISTINCT ON (sp_start_utc) * FROM {KEEP} "
        "ORDER BY sp_start_utc, fetched_at_utc DESC, landing_id DESC"
    )
    if cur.rowcount != periods:
        raise SystemExit(f"restored {cur.rowcount}, expected {periods}; rolling back")
    cur.execute(
        f"SELECT setval(pg_get_serial_sequence('{TABLE}', 'landing_id'), max(landing_id))"
        f" FROM {KEEP}"
    )
    cur.execute(f"DROP TABLE {KEEP}")
    print(f"restored {periods:,} periods, dropped the parked copy")
