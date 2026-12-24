{{ config(materialized='view') }}

/*
    mart_excluded_parts — mart_excluded_scores one month at a time, for the same
    reason as mart_accuracy_parts.
*/

with degraded as (

    {{ degraded_windows() }}

),

scored as (

    select
        f.model_version,
        f.run_at_utc,
        f.target_sp_start_utc,
        d.from_utc,
        d.until_utc,
        d.reason
    from {{ source('register', 'reg_forecast_point') }} f
    join {{ source('register', 'reg_forecast_score') }} s
      on s.forecast_id = f.forecast_id
    join degraded d
      on d.model_version = f.model_version
     and f.run_at_utc >= d.from_utc
     and f.run_at_utc <  d.until_utc

)

select
    date_trunc('month', run_at_utc at time zone 'UTC')::date as period_month,
    model_version,
    reason,
    count(*)                    as n_excluded,
    min(run_at_utc)             as first_issued,
    max(run_at_utc)             as last_issued,
    min(target_sp_start_utc)    as first_target,
    max(target_sp_start_utc)    as last_target
from scored
group by 1, 2, 3
