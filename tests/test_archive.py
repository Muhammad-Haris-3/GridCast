"""A month may leave the database only if nothing is lost and no figure moves."""

from __future__ import annotations

import hashlib
import os
import uuid
from datetime import UTC, date, datetime, timedelta

import pytest

from gridcast import archive

needs_db = pytest.mark.skipif(
    not os.environ.get("GRIDCAST_DATABASE_URL"), reason="needs a database"
)

MONTH = date(2025, 3, 1)
MODELS = ("archive-probe-a", "archive-probe-b")


def test_a_month_waits_until_no_reader_needs_it(monkeypatch: pytest.MonkeyPatch) -> None:
    sealed = [{"period_month": date(2026, m, 1)} for m in (10, 11)]
    monkeypatch.setattr(archive, "fetch_all", lambda *a, **k: sealed)
    # November ended on 1 December; the planner reads 30 days back.
    assert archive.eligible(date(2026, 12, 31)) == [date(2026, 10, 1)]
    assert archive.eligible(date(2027, 1, 1)) == [date(2026, 10, 1), date(2026, 11, 1)]


def test_a_month_covers_every_day_once() -> None:
    february = archive.days(date(2028, 2, 1))
    assert len(february) == 29
    assert february[0]["start"] == datetime(2028, 2, 1, tzinfo=UTC)
    assert february[-1]["end"] == datetime(2028, 3, 1, tzinfo=UTC)
    assert all(a["end"] == b["start"] for a, b in zip(february, february[1:], strict=False))


def _clean(cur) -> None:
    cur.execute(
        "DELETE FROM register.reg_forecast_score WHERE forecast_id IN"
        " (SELECT forecast_id FROM register.reg_forecast_point WHERE model_version = ANY(%s))",
        (list(MODELS),),
    )
    cur.execute(
        "DELETE FROM register.reg_forecast_point WHERE model_version = ANY(%s)", (list(MODELS),)
    )
    for table in ("reg_accuracy_archive", "reg_archive", "reg_forecast_seal"):
        cur.execute(f"DELETE FROM register.{table} WHERE period_month = %s", (MONTH,))


@pytest.fixture
def month_of_forecasts():
    """Two models over the old month and a recent day, scored but for one row."""
    from gridcast.db import connect

    runs = [
        datetime(2025, 3, 4, 7, 13, 5, 123456, tzinfo=UTC),
        datetime(2025, 3, 31, 23, 59, tzinfo=UTC),
    ]
    runs.append(datetime.now(UTC) - timedelta(days=9))
    with connect() as conn, conn.cursor() as cur:
        _clean(cur)
        k = 0
        for run in runs:
            for model in MODELS:
                for horizon in (1, 10, 30, 90):
                    k += 1
                    fid = uuid.uuid4()
                    has_band = model == MODELS[0]
                    cur.execute(
                        "INSERT INTO register.reg_forecast_point (forecast_id, model_version,"
                        " run_id, run_at_utc, target_sp_start_utc, horizon_periods, point_gco2_kwh,"
                        " q10_gco2_kwh, q90_gco2_kwh, q025_gco2_kwh, q975_gco2_kwh, code_commit,"
                        " feature_snapshot_hash, row_hash)"
                        " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'test',%s,%s)",
                        (fid, model, uuid.uuid4(), run, run + timedelta(minutes=30 * horizon))
                        + (horizon, 100 + k / 7)
                        + ((90, 130 + k, 80, 150 + k) if has_band else (None,) * 4)
                        + (b"\x00" * 32, hashlib.sha256(str(k).encode()).digest()),
                    )
                    if (run, model, horizon) == (runs[0], MODELS[1], 90):
                        continue  # never scored, so its partner is not comparable either
                    cur.execute(
                        "INSERT INTO register.reg_forecast_score (forecast_id, actual_gco2_kwh,"
                        " abs_error, sq_error, in_80_interval, in_95_interval,"
                        " scale_mae_seasonal_naive, scoring_commit)"
                        " VALUES (%s, 110, %s, %s, %s, %s, 33.3, 'test')",
                        (fid, k / 3, (k / 3) ** 2, has_band and k % 2 == 0, has_band or None),
                    )
        cur.execute(
            "INSERT INTO register.reg_forecast_seal"
            " (period_month, row_count, seal_hash, sealed_by_commit)"
            " SELECT %s, count(*),"
            " sha256(string_agg(encode(row_hash, 'hex'), '' ORDER BY forecast_id)::bytea), 'test'"
            " FROM register.reg_forecast_point"
            " WHERE run_at_utc >= '2025-03-01+00' AND run_at_utc < '2025-04-01+00'",
            (MONTH,),
        )
    yield
    with connect() as conn, conn.cursor() as cur:
        _clean(cur)


def _figures():
    from gridcast.db import connect

    with connect() as conn, conn.cursor() as cur:
        return archive.published_figures(cur)


def _count() -> int:
    from gridcast.db import fetch_one

    return fetch_one(
        "SELECT count(*) AS n FROM register.reg_forecast_point"
        " WHERE run_at_utc < '2025-04-01+00' AND model_version = ANY(%s)",
        (list(MODELS),),
    )["n"]


def _export(tmp_path, monkeypatch) -> tuple[dict, dict[str, bytes]]:
    import json

    files: dict[str, bytes] = {}

    def publish(month, blob):
        files["blob"] = blob
        return "https://example.invalid/file"

    monkeypatch.setattr(archive, "publish", publish)
    monkeypatch.setattr(archive, "download", lambda url: files["blob"])
    monkeypatch.setattr(archive, "MANIFEST_DIR", tmp_path)
    archive.export(MONTH)
    return json.loads((tmp_path / "2025-03.json").read_text(encoding="utf-8")), files


@needs_db
def test_archiving_a_month_changes_no_published_figure(
    month_of_forecasts, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = _figures()
    assert any("archive-probe-a" in row for row in before[0]), "the fixture must be published"

    manifest, _ = _export(tmp_path, monkeypatch)
    assert (manifest["row_count"], manifest["score_count"]) == (16, 15)

    assert archive.prune(MONTH, manifest) == 16
    assert _count() == 0
    assert _figures() == before
    archive.reclaim(16)  # must run on a live database, outside a transaction
    assert _figures() == before


@needs_db
@pytest.mark.parametrize("change", ["file", "score", "row"])
def test_any_difference_stops_the_removal(
    change: str, month_of_forecasts, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from gridcast.db import connect

    manifest, files = _export(tmp_path, monkeypatch)
    where = (
        " WHERE forecast_id = (SELECT f.forecast_id FROM register.reg_forecast_point f"
        " JOIN register.reg_forecast_score s USING (forecast_id)"
        " WHERE f.run_at_utc < '2025-04-01+00' AND f.model_version = 'archive-probe-a' LIMIT 1)"
    )
    if change == "file":
        files["blob"] = archive.pack(archive.unpack(files["blob"])[:-1])
    else:
        table, column = {
            "score": ("reg_forecast_score", "abs_error"),
            "row": ("reg_forecast_point", "point_gco2_kwh"),
        }[change]
        with connect() as conn, conn.cursor() as cur:
            cur.execute(f"UPDATE register.{table} SET {column} = {column} + 0.001{where}")

    with pytest.raises(archive.ArchiveError):
        archive.prune(MONTH, manifest)
    assert _count() == 16, "nothing may be removed"


def test_export_waits_when_the_transfer_allowance_is_short(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("sys.argv", ["archive", "--export"])
    monkeypatch.setattr(archive, "record_on_exit", lambda job: None)
    monkeypatch.setattr(archive, "eligible", lambda: [date(2026, 11, 1)])
    monkeypatch.setattr(archive, "should_decline", lambda job: True)
    monkeypatch.setattr(archive, "export", lambda month: pytest.fail("read a month out anyway"))
    assert archive.main() == 0
