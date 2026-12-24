{{ config(materialized='view') }}

/*
    mart_live_accuracy — rolling out-of-sample accuracy from the live register.

    THIS IS WHERE FR-20's "IDENTICAL PERIODS" IS ENFORCED.

    A forecast point is only comparable if every model issuing at that run_at
    also forecast that target. Without the restriction, GridCast would be
    credited with periods the ESO never attempted — the ESO forecast reaches
    about 47 hours, so the final two horizons of every run have no benchmark —
    and its apparent lead would grow purely from scoring a different set.

    That is precisely the quiet advantage this project exists not to take, so it
    is enforced in the model rather than left to whoever writes the next query.

    Every row carries `n`. NFR-9 forbids publishing an accuracy figure without
    its sample size, and the cheapest way to comply is to make the number
    unobtainable without the count beside it.

    A VIEW, not a table: the register is small, the aggregate is cheap, and a
    stored copy could go stale against the evidence it claims to summarise.

    SCORES FROM A DEGRADED CONFIGURATION ARE EXCLUDED. A model that issued
    without the inputs it was built on is not the model this row claims to
    measure, and because the aggregate groups over the whole register those
    points would otherwise be pooled with valid ones the moment the model
    resumed. The windows are declared in the degraded_windows macro and the
    excluded points are published, with their count and the reason, by
    mart_excluded_scores. Nothing is removed from the register itself.

    Months live in two places and are added up here: recent ones in the register,
    through mart_accuracy_parts, and archived ones as the sums that view held
    when they left. A month is in exactly one of them.
*/

with parts as (

    select * from {{ ref('mart_accuracy_parts') }}
    union all
    select * from {{ source('register', 'reg_accuracy_archive') }}

)

select
    model_version,
    horizon_group,
    sum(n)::bigint                                  as n,
    round(sum(sum_abs_error) / sum(n), 3)           as mae,
    round(sqrt(sum(sum_sq_error) / sum(n)), 3)      as rmse,
    round(sum(sum_abs_error) / sum(n) / nullif(max(max_scale), 0), 4) as mase,
    round(sum(sum_width_80) / nullif(sum(n_width_80), 0), 2) as interval_width_80,
    round(sum(n_in_80) / sum(n), 4)                 as coverage_80,
    round(sum(n_in_95) / sum(n), 4)                 as coverage_95,
    min(first_target)                               as first_target,
    max(last_target)                                as last_target
from parts
group by model_version, horizon_group
order by horizon_group, mae
