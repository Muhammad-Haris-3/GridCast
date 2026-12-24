{{ config(materialized='view') }}

/*
    mart_excluded_scores — what mart_live_accuracy leaves out, and why.

    An exclusion nobody can see is an edit. This model is the difference: the
    accuracy surface drops scores issued in a configuration the model was not
    built for, and this publishes exactly how many, over what window, for what
    stated reason. The two models read the same declaration in the
    degraded_windows macro, so they cannot come to disagree about the boundary.

    The register keeps every row. These forecasts were genuinely issued, before
    the outcome existed, and the seals cover them. They are excluded from a
    claim about a MODEL, not from the record of what was published.

    Empty is the healthy state, and an empty result here is not the same as
    this model being absent — which is why the accuracy payload carries the
    count rather than only listing rows when there are any.
*/

with parts as (

    select * from {{ ref('mart_excluded_parts') }}
    union all
    select * from {{ source('register', 'reg_excluded_archive') }}

)

select
    model_version,
    reason,
    sum(n_excluded)::bigint     as n_excluded,
    min(first_issued)           as first_issued,
    max(last_issued)            as last_issued,
    min(first_target)           as first_target,
    max(last_target)            as last_target
from parts
group by model_version, reason
