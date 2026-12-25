"""Move closed months of the register to GitHub, so issuing never runs out of room.

    python -m gridcast.archive --export   # publish eligible months, write manifests
    python -m gridcast.archive --prune    # remove months whose manifest is on main

A month is eligible once it is sealed and ended KEEP_DAYS ago, so the database
always holds the last one to two months and every reader of recent rows is
untouched.

Two steps with a git push between them, because the order is the guarantee:
nothing is deleted until its manifest is public. Pruning then trusts nothing it
has not just checked. It downloads the published file as anyone else would,
matches it to the manifest, recomputes the month's seal from it, and compares
every day of it with the live rows. The deletion is one transaction that also
reads the published accuracy before and after, and rolls back if a digit moved.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import lzma
import subprocess
import tempfile
import urllib.request
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from gridcast.config import get_settings
from gridcast.db import connect, fetch_all
from gridcast.usage import record_on_exit, should_decline

ROOT = Path(__file__).resolve().parent.parent
MANIFEST_DIR = ROOT / "archive"
REPO = "Muhammad-Haris-3/GridCast"

# The planner's hit rate reads 30 days of runs. A month leaves only when its
# last run is older than that.
KEEP_DAYS = 31

NEON_LIMIT_BYTES = 1024 * 1024 * 1024

POINT_COLUMNS = (
    "forecast_id", "model_version", "run_id", "run_at_utc", "target_sp_start_utc",
    "horizon_periods", "point_gco2_kwh", "q025_gco2_kwh", "q10_gco2_kwh", "q90_gco2_kwh",
    "q975_gco2_kwh", "code_commit", "feature_snapshot_hash", "row_hash", "created_at_utc",
)  # fmt: skip
SCORE_COLUMNS = (
    "scored_at_utc", "actual_gco2_kwh", "abs_error", "sq_error", "pinball_10", "pinball_90",
    "in_80_interval", "in_95_interval", "scale_mae_seasonal_naive", "scoring_commit",
)  # fmt: skip
HEADER = ",".join(POINT_COLUMNS + SCORE_COLUMNS)

# One row as one CSV line, built by Postgres, so the file and the live rows can
# be compared by hash without sending the rows twice. No column holds a comma.
LINE = "concat_ws(',', {})".format(
    ", ".join(
        [f"coalesce(f.{c}::text, '')" for c in POINT_COLUMNS]
        + [f"coalesce(s.{c}::text, '')" for c in SCORE_COLUMNS]
    )
)
ROWS = """
      FROM register.reg_forecast_point f
      LEFT JOIN register.reg_forecast_score s ON s.forecast_id = f.forecast_id
     WHERE f.run_at_utc >= %(start)s AND f.run_at_utc < %(end)s
"""


class ArchiveError(RuntimeError):
    """The archive and the register do not agree. Nothing was removed."""


def month_end(month: date) -> date:
    return (month.replace(day=28) + timedelta(days=4)).replace(day=1)


def bounds(month: date) -> dict[str, datetime]:
    end = month_end(month)
    return {
        "start": datetime(month.year, month.month, 1, tzinfo=UTC),
        "end": datetime(end.year, end.month, 1, tzinfo=UTC),
    }


def days(month: date) -> list[dict[str, datetime]]:
    b = bounds(month)
    n = (b["end"] - b["start"]).days
    return [
        {"start": b["start"] + timedelta(days=i), "end": b["start"] + timedelta(days=i + 1)}
        for i in range(n)
    ]


def manifest_path(month: date) -> Path:
    return MANIFEST_DIR / f"{month:%Y-%m}.json"


def eligible(today: date | None = None) -> list[date]:
    today = today or datetime.now(UTC).date()
    rows = fetch_all(
        "SELECT period_month FROM register.reg_forecast_seal"
        " WHERE period_month NOT IN (SELECT period_month FROM register.reg_archive)"
        " ORDER BY period_month"
    )
    months = [r["period_month"] for r in rows]
    return [m for m in months if month_end(m) + timedelta(days=KEEP_DAYS) <= today]


def read_day(cur: Any, day: dict[str, datetime]) -> list[str]:
    cur.execute(f"SELECT {LINE} AS line {ROWS} ORDER BY f.forecast_id", day)
    return [r["line"] for r in cur.fetchall()]


def day_hash(lines: list[str]) -> str:
    return hashlib.sha256("\n".join(lines).encode()).hexdigest() if lines else ""


def live_day_hash(cur: Any, day: dict[str, datetime]) -> str:
    cur.execute(
        f"SELECT encode(sha256(convert_to(string_agg({LINE}, E'\\n' ORDER BY f.forecast_id),"
        f" 'UTF8')), 'hex') AS h {ROWS}",
        day,
    )
    return cur.fetchone()["h"] or ""


def seal_of(lines: list[str]) -> str:
    """The month's seal, recomputed from the file: gridcast/seal.py's definition."""
    i = POINT_COLUMNS.index("row_hash")
    pairs = sorted((f[0], f[i].removeprefix("\\x")) for f in (line.split(",") for line in lines))
    return hashlib.sha256("".join(h for _, h in pairs).encode()).hexdigest()


def stored_seal(month: date) -> dict[str, Any]:
    rows = fetch_all(
        "SELECT row_count, encode(seal_hash, 'hex') AS seal"
        " FROM register.reg_forecast_seal WHERE period_month = %s",
        (month,),
    )
    if not rows:
        raise ArchiveError(f"{month:%Y-%m} is not sealed")
    return rows[0]


def check_seal(month: date, lines: list[str]) -> dict[str, Any]:
    seal = stored_seal(month)
    if len(lines) != seal["row_count"] or seal_of(lines) != seal["seal"]:
        raise ArchiveError(f"{month:%Y-%m}: {len(lines):,} rows do not match the month's seal")
    return seal


def pack(lines: list[str]) -> bytes:
    return lzma.compress(("\n".join([HEADER, *lines]) + "\n").encode())


def unpack(blob: bytes) -> list[str]:
    header, *lines = lzma.decompress(blob).decode().splitlines()
    if header != HEADER:
        raise ArchiveError("the archive's columns are not the ones this code knows")
    return lines


def publish(month: date, blob: bytes) -> str:
    """Attach the file to its own release. Returns the public URL."""
    tag, name = f"register-{month:%Y-%m}", f"register-{month:%Y-%m}.csv.xz"
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / name
        path.write_bytes(blob)
        base = ["gh", "release"]
        exists = subprocess.run([*base, "view", tag, "-R", REPO], capture_output=True).returncode
        if exists != 0:
            notes = (
                f"Every forecast GridCast issued in {month:%B %Y}, with its score. "
                f"Checked against seals/{month:%Y-%m}.json; see archive/{month:%Y-%m}.json."
            )
            subprocess.run(
                [*base, "create", tag, "-R", REPO, "--title", f"Forecast register {month:%B %Y}"]
                + ["--notes", notes, "--latest=false"],
                check=True,
            )
        subprocess.run([*base, "upload", tag, str(path), "-R", REPO, "--clobber"], check=True)
    return f"https://github.com/{REPO}/releases/download/{tag}/{name}"


def download(url: str) -> bytes:
    with urllib.request.urlopen(url, timeout=120) as response:
        return response.read()


def export(month: date) -> None:
    lines: list[str] = []
    with connect() as conn, conn.cursor() as cur:
        for day in days(month):
            lines += read_day(cur, day)
    seal = check_seal(month, lines)
    blob = pack(lines)
    url = publish(month, blob)
    MANIFEST_DIR.mkdir(exist_ok=True)
    manifest = {
        "period_month": f"{month:%Y-%m}",
        "row_count": len(lines),
        "score_count": sum(line.split(",")[len(POINT_COLUMNS)] != "" for line in lines),
        "seal_hash": seal["seal"],
        "file_sha256": hashlib.sha256(blob).hexdigest(),
        "file_bytes": len(blob),
        "url": url,
        "exported_at_utc": datetime.now(UTC).isoformat(timespec="seconds"),
    }
    text = json.dumps(manifest, indent=2) + "\n"
    manifest_path(month).write_text(text, encoding="utf-8", newline="\n")
    print(f"  {month:%Y-%m}: {len(lines):,} rows, {len(blob) / 1e6:.1f} MB -> {url}")


def manifest_is_public(month: date) -> bool:
    """Whether origin/main already carries exactly this manifest."""
    shown = subprocess.run(
        ["git", "show", f"origin/main:archive/{month:%Y-%m}.json"],
        cwd=ROOT,
        capture_output=True,
    )
    return shown.returncode == 0 and json.loads(shown.stdout) == json.loads(
        manifest_path(month).read_text(encoding="utf-8")
    )


PUBLISHED = (
    "SELECT to_jsonb(m)::text AS row FROM marts.mart_live_accuracy m ORDER BY 1",
    "SELECT to_jsonb(m)::text AS row FROM marts.mart_excluded_scores m ORDER BY 1",
)


def published_figures(cur: Any) -> list[list[str]]:
    out = []
    for query in PUBLISHED:
        cur.execute(query)
        out.append([r["row"] for r in cur.fetchall()])
    return out


def prune(month: date, manifest: dict[str, Any]) -> int:
    """Remove one archived month. Every check comes before the first DELETE."""
    blob = download(manifest["url"])
    if hashlib.sha256(blob).hexdigest() != manifest["file_sha256"]:
        raise ArchiveError(f"{month:%Y-%m}: the published file is not the one in the manifest")
    lines = unpack(blob)
    check_seal(month, lines)

    run_at = POINT_COLUMNS.index("run_at_utc")
    by_day: dict[str, list[str]] = {}
    for line in lines:
        by_day.setdefault(line.split(",")[run_at][:10], []).append(line)

    span = bounds(month)
    with connect() as conn, conn.cursor() as cur:
        for day in days(month):
            if live_day_hash(cur, day) != day_hash(by_day.get(f"{day['start']:%Y-%m-%d}", [])):
                raise ArchiveError(f"{day['start']:%Y-%m-%d}: the file differs from the register")

        before = published_figures(cur)
        cur.execute(
            """
            INSERT INTO register.reg_archive
                (period_month, row_count, score_count, first_issued, last_issued,
                 file_sha256, url, archived_by_commit)
            SELECT %(month)s, count(*), count(s.forecast_id), min(f.run_at_utc),
                   max(f.run_at_utc), %(sha)s, %(url)s, %(commit)s
            """
            + ROWS,
            {
                **span,
                "month": month,
                "sha": manifest["file_sha256"],
                "url": manifest["url"],
                "commit": get_settings().build_id,
            },
        )
        for archive, parts in (
            ("reg_accuracy_archive", "mart_accuracy_parts"),
            ("reg_excluded_archive", "mart_excluded_parts"),
        ):
            cur.execute(
                f"INSERT INTO register.{archive} SELECT * FROM marts.{parts}"
                " WHERE period_month = %s",
                (month,),
            )
        cur.execute(
            "DELETE FROM register.reg_forecast_score s USING register.reg_forecast_point f"
            " WHERE f.forecast_id = s.forecast_id"
            " AND f.run_at_utc >= %(start)s AND f.run_at_utc < %(end)s",
            span,
        )
        cur.execute(
            "DELETE FROM register.reg_forecast_point"
            " WHERE run_at_utc >= %(start)s AND run_at_utc < %(end)s",
            span,
        )
        if cur.rowcount != manifest["row_count"]:
            raise ArchiveError(f"{month:%Y-%m}: would remove {cur.rowcount:,} rows")
        if published_figures(cur) != before:
            raise ArchiveError(f"{month:%Y-%m}: the published accuracy would change")
    print(f"  {month:%Y-%m}: {len(lines):,} rows verified and removed; accuracy unchanged")
    return len(lines)


def reclaim(removed: int) -> None:
    """Hand the freed pages back, smallest object first, never past the limit.

    Deleted rows leave room inside the files, which is enough to keep them from
    growing. Shrinking the files is what gives dbt its working space back. A
    rebuild needs room for the new copy first, so each is skipped unless it fits.
    """
    tables = ("register.reg_forecast_score", "register.reg_forecast_point")
    with connect() as conn:
        conn.commit()
        conn.autocommit = True
        cur = conn.cursor()

        def free() -> int:
            cur.execute("SELECT sum(pg_database_size(oid)) AS b FROM pg_database")
            return NEON_LIMIT_BYTES - int(cur.fetchone()["b"])

        for table in tables:
            cur.execute(f"VACUUM (ANALYZE) {table}")
        cur.execute(f"SELECT count(*) AS n FROM {tables[1]}")
        kept = cur.fetchone()["n"]
        fraction = kept / (kept + removed)
        cur.execute(
            "SELECT indexrelid::regclass::text AS name, pg_relation_size(indexrelid) AS size"
            " FROM pg_index WHERE indrelid = ANY(%s::regclass[]) ORDER BY 2",
            (list(tables),),
        )
        work = [(f"REINDEX INDEX {r['name']}", r["size"]) for r in cur.fetchall()]
        for table in tables:
            cur.execute("SELECT pg_total_relation_size(%s::regclass) AS size", (table,))
            work.append((f"VACUUM FULL {table}", cur.fetchone()["size"]))
        start = free()
        for statement, size in work:
            if size * fraction * 1.2 > free():
                print(f"  not enough room for {statement}; its space is reused instead")
                continue
            cur.execute(statement)
        print(f"  free space {start / 1048576:.0f} MB -> {free() / 1048576:.0f} MB")


def main() -> int:
    record_on_exit("archive")
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--export", action="store_true", help="Publish eligible months")
    group.add_argument("--prune", action="store_true", help="Remove months already published")
    args = parser.parse_args()

    months = eligible()
    if not months:
        print("no closed month is old enough to archive")
        return 0
    # Reading a month out costs up to ~5% of the allowance (250 MB on 2026-12-24).
    if args.export and should_decline("archive"):
        return 0

    removed = 0
    for month in months:
        if args.export:
            if manifest_path(month).exists():
                print(f"  {month:%Y-%m}: already published")
            else:
                export(month)
        elif not manifest_path(month).exists() or not manifest_is_public(month):
            print(f"  {month:%Y-%m}: its manifest is not on main yet; left in place")
        else:
            manifest = json.loads(manifest_path(month).read_text(encoding="utf-8"))
            removed += prune(month, manifest)
    if removed:
        reclaim(removed)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
