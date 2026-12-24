{{ config(materialized='view') }}

/*
    mart_accuracy_parts — the sums behind mart_live_accuracy, one month at a time.

    A closed month leaves the database for its GitHub release after a month
    (gridcast/archive.py), and what stays is its rows of this view, copied to
    register.reg_accuracy_archive in the transaction that removes them. Sums
    rather than averages, because sums of months add up to the exact figure.

    The split is clean: a target is comparable or not within a single run, and a
    run belongs to one month. mart_live_accuracy explains the rules applied here.
*/

with scored as (

    select
        f.forecast_id,
        f.model_version,
        f.run_at_utc,
        f.target_sp_start_utc,
        f.horizon_periods,
        s.actual_gco2_kwh,
        s.abs_error,
        s.sq_error,
        s.in_80_interval,
        s.in_95_interval,
        s.scale_mae_seasonal_naive,
        f.q90_gco2_kwh - f.q10_gco2_kwh as interval_width_80
    from {{ source('register', 'reg_forecast_point') }} f
    join {{ source('register', 'reg_forecast_score') }} s
      on s.forecast_id = f.forecast_id
    where not exists (
        select 1
        from ({{ degraded_windows() }}) d
        where d.model_version = f.model_version
          and f.run_at_utc >= d.from_utc
          and f.run_at_utc <  d.until_utc
    )

),

models_issuing as (

    -- How many distinct models forecast at each issue time. A target is
    -- comparable only when every one of them covered it.
    --
    -- The exclusion is repeated here and is not optional. Counting a degraded
    -- model as a participant would make every target it forecast uncomparable
    -- for everybody else, quietly deleting three days of valid B0, B1 and ESO
    -- points along with the invalid G2 ones.
    select run_at_utc, count(distinct model_version) as models_at_issue
    from {{ source('register', 'reg_forecast_point') }} f
    where not exists (
        select 1
        from ({{ degraded_windows() }}) d
        where d.model_version = f.model_version
          and f.run_at_utc >= d.from_utc
          and f.run_at_utc <  d.until_utc
    )
    group by run_at_utc

),

comparable as (

    select s.run_at_utc, s.target_sp_start_utc
    from scored s
    join models_issuing m on m.run_at_utc = s.run_at_utc
    group by s.run_at_utc, s.target_sp_start_utc, m.models_at_issue
    having count(distinct s.model_version) = max(m.models_at_issue)

),

horizon_grouped as (

    select
        s.*,
        case
            when s.horizon_periods between 1 and 6   then 'H1'
            when s.horizon_periods between 7 and 24  then 'H2'
            when s.horizon_periods between 25 and 48 then 'H3'
            else 'H4'
        end as horizon_group
    from scored s
    join comparable c
      on c.run_at_utc = s.run_at_utc
     and c.target_sp_start_utc = s.target_sp_start_utc

)

select
    date_trunc('month', run_at_utc at time zone 'UTC')::date as period_month,
    model_version,
    horizon_group,
    count(*)                                  as n,
    sum(abs_error)                            as sum_abs_error,
    sum(sq_error)                             as sum_sq_error,
    max(scale_mae_seasonal_naive)             as max_scale,
    sum(interval_width_80)                    as sum_width_80,
    count(interval_width_80)                  as n_width_80,
    count(*) filter (where in_80_interval)    as n_in_80,
    count(*) filter (where in_95_interval)    as n_in_95,
    min(target_sp_start_utc)                  as first_target,
    max(target_sp_start_utc)                  as last_target
from horizon_grouped
group by 1, 2, 3
