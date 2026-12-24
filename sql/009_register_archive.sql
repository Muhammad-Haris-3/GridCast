-- GridCast — 009 Register archive
-- Idempotent.
--
-- The register grows ~5 MB a day and Neon's free tier stops at 1024 MB. On
-- 2026-12-20 it stopped there, and four days of forecasts were never issued.
--
-- A closed, sealed month is published as a GitHub release, checked back against
-- this database row for row, and only then removed from it (gridcast/archive.py).
-- What stays here is what the published figures need: the sums behind accuracy,
-- which are exact because every row of the accuracy mart belongs to one month.

CREATE TABLE IF NOT EXISTS register.reg_archive (
    period_month       date        PRIMARY KEY
        REFERENCES register.reg_forecast_seal (period_month),
    row_count          bigint      NOT NULL,
    score_count        bigint      NOT NULL,
    first_issued       timestamptz NOT NULL,
    last_issued        timestamptz NOT NULL,
    file_sha256        text        NOT NULL,
    url                text        NOT NULL,
    archived_at_utc    timestamptz NOT NULL DEFAULT now(),
    archived_by_commit text        NOT NULL
);

CREATE TABLE IF NOT EXISTS register.reg_accuracy_archive (
    period_month  date        NOT NULL,
    model_version text        NOT NULL,
    horizon_group text        NOT NULL,
    n             bigint      NOT NULL,
    sum_abs_error numeric     NOT NULL,
    sum_sq_error  numeric     NOT NULL,
    max_scale     numeric     NOT NULL,
    sum_width_80  numeric,
    n_width_80    bigint      NOT NULL,
    n_in_80       bigint      NOT NULL,
    n_in_95       bigint      NOT NULL,
    first_target  timestamptz NOT NULL,
    last_target   timestamptz NOT NULL,
    PRIMARY KEY (period_month, model_version, horizon_group)
);

CREATE TABLE IF NOT EXISTS register.reg_excluded_archive (
    period_month  date        NOT NULL,
    model_version text        NOT NULL,
    reason        text        NOT NULL,
    n_excluded    bigint      NOT NULL,
    first_issued  timestamptz NOT NULL,
    last_issued   timestamptz NOT NULL,
    first_target  timestamptz NOT NULL,
    last_target   timestamptz NOT NULL,
    PRIMARY KEY (period_month, model_version, reason)
);

GRANT SELECT ON register.reg_archive, register.reg_accuracy_archive,
    register.reg_excluded_archive TO gridcast_app, gridcast_readonly;
