"""Where the database's bytes are. Read-only.

    python scripts/storage_report.py

Neon refuses every write once the project passes its size limit, and the first
sign of that is a job failing somewhere unrelated. This says which table grew,
and whether an interrupted prune left a landing table missing.
"""

from gridcast.db import fetch_all

SIZES_SQL = """
SELECT n.nspname || '.' || c.relname AS name,
       pg_total_relation_size(c.oid) AS total,
       pg_indexes_size(c.oid) AS indexes,
       c.reltuples::bigint AS rows_est
  FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
 WHERE c.relkind IN ('r', 'm') AND n.nspname NOT IN ('pg_catalog', 'information_schema')
 ORDER BY pg_total_relation_size(c.oid) DESC
"""
INDEXES_SQL = """
SELECT schemaname || '.' || relname AS tbl, indexrelname AS idx,
       pg_relation_size(indexrelid) AS size, idx_scan
  FROM pg_stat_user_indexes ORDER BY pg_relation_size(indexrelid) DESC LIMIT 15
"""
DATABASES_SQL = "SELECT datname, pg_database_size(oid) AS size FROM pg_database ORDER BY 2 DESC"
GROWTH_SQL = """
SELECT (run_at_utc AT TIME ZONE 'UTC')::date AS day, count(*) AS n,
       count(DISTINCT run_at_utc) AS runs, count(DISTINCT model_version) AS models
  FROM register.reg_forecast_point
 WHERE run_at_utc >= now() - interval '10 days' GROUP BY 1 ORDER BY 1
"""


def mb(n: int) -> str:
    return f"{n / 1024 / 1024:8.1f} MB"


def main() -> None:
    print("databases (Neon counts all of them)")
    for r in fetch_all(DATABASES_SQL):
        print(f"  {r['datname']:<30} {mb(r['size'])}")
    print("tables")
    for r in fetch_all(SIZES_SQL):
        print(
            f"  {r['name']:<44} {mb(r['total'])}  indexes {mb(r['indexes'])}"
            f"  ~{r['rows_est']:,} rows"
        )
    print("largest indexes")
    for r in fetch_all(INDEXES_SQL):
        print(f"  {r['tbl']}.{r['idx']:<34} {mb(r['size'])}  {r['idx_scan']:,} scans")
    print("forecasts issued per day")
    for r in fetch_all(GROWTH_SQL):
        print(f"  {r['day']}  {r['n']:>7,} rows  {r['runs']:>3} runs  {r['models']} models")


if __name__ == "__main__":
    main()
