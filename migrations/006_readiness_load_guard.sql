-- 006_readiness_load_guard.sql -- do not rate the load ratio off a tiny base.
-- After a layoff (illness, travel) the 28-day chronic load is near zero, so one
-- easy run gives ACWR 2-3 and readiness went red. Below readiness_acwr_min_chronic
-- the load input is 'unknown' (never darkens the light) with its own reason.
-- 004/005 are already applied on .227, so this is a new migration. The new column
-- goes last: CREATE OR REPLACE VIEW may only append columns. Grants survive.

insert into analysis_config (key, value, description) values
    ('readiness_acwr_min_chronic', 15,
     'Below this 28-day average daily load (yesterday) the load ratio is not rated: '
     'load_light is unknown. 15 sits just under the 10th percentile of real history')
on conflict (key) do nothing;

create or replace view readiness_daily as
with inputs as (
    select
        s.date,
        sv.total_ratio        as sleep_ratio,
        hv.date is not null   as hrv_row_present,
        hv.last_night_avg_ms  as hrv_last_night_ms,
        hv.band               as hrv_band,
        tl.date is not null   as load_row_present,
        tl.acwr               as acwr_previous_day,
        tl.chronic_load       as chronic_load_previous_day
    from sleep_daily s
    left join sleep_vs_baseline sv on sv.date = s.date
    left join hrv_vs_baseline hv   on hv.date = s.date
    left join training_load tl     on tl.date = s.date - 1
),
lit as (
    select
        i.*,
        case
            when i.sleep_ratio is null then 'unknown'
            when i.sleep_ratio < analysis_cfg('readiness_sleep_red_ratio') then 'red'
            when i.sleep_ratio < analysis_cfg('readiness_sleep_ok_ratio')  then 'yellow'
            else 'green'
        end as sleep_light,
        coalesce(i.hrv_band, 'unknown') as hrv_light,
        case
            when i.acwr_previous_day is null then 'unknown'
            when i.chronic_load_previous_day < analysis_cfg('readiness_acwr_min_chronic')
                then 'unknown'
            when i.acwr_previous_day > analysis_cfg('readiness_acwr_red')    then 'red'
            when i.acwr_previous_day > analysis_cfg('readiness_acwr_yellow') then 'yellow'
            else 'green'
        end as load_light
    from inputs i
)
select
    l.date,
    l.sleep_ratio,
    l.sleep_light,
    l.hrv_last_night_ms,
    l.hrv_light,
    l.acwr_previous_day,
    l.load_light,
    case
        when 'red'    in (l.sleep_light, l.hrv_light, l.load_light) then 'red'
        when 'yellow' in (l.sleep_light, l.hrv_light, l.load_light) then 'yellow'
        when 'green'  in (l.sleep_light, l.hrv_light, l.load_light) then 'green'
        else 'unknown'
    end as light,
    array_remove(array[
        case
            when l.sleep_light = 'unknown' then 'sleep no baseline yet'
            when l.sleep_light <> 'green'
                then 'sleep ' || round((l.sleep_ratio * 100)::numeric)::text || '% of usual'
        end,
        case
            when l.hrv_light = 'red'    then 'HRV well below normal range'
            when l.hrv_light = 'yellow' then 'HRV below normal range'
            when l.hrv_light = 'unknown' and l.hrv_row_present
                then 'HRV no baseline yet'
            when l.hrv_light = 'unknown'
                then 'HRV no data'
        end,
        case
            when l.load_light = 'unknown' and l.acwr_previous_day is not null
                then 'load too little recent training to compare'
            when l.load_light <> 'green' and l.acwr_previous_day is not null
                then 'load ratio ' || round(l.acwr_previous_day::numeric, 2)::text
            when l.load_light = 'unknown' and l.load_row_present
                then 'load no baseline yet'
            when l.load_light = 'unknown'
                then 'load no data'
        end
    ], null) as reasons,
    l.chronic_load_previous_day
from lit l
order by l.date;

comment on column readiness_daily.load_light is
    'green at or below readiness_acwr_yellow, red above readiness_acwr_red, yellow '
    'between. unknown with no load ratio, or when chronic_load_previous_day is below '
    'readiness_acwr_min_chronic (too little recent training for the ratio to mean anything).';
comment on column readiness_daily.reasons is
    'Plain-word reasons for every input that is not green, in the fixed order sleep, '
    'HRV, load. Examples: ''sleep 78% of usual'', ''HRV below normal range'', '
    '''load ratio 1.42'', ''load too little recent training to compare''. An input '
    'with no data says ''... no data''; an input with data but too short a baseline '
    'says ''... no baseline yet''. Empty only when all three inputs are green -- an '
    'unknown input is a reason, it just does not darken the light.';
comment on column readiness_daily.chronic_load_previous_day is
    'training_load.chronic_load for yesterday: the base the load ratio divides by.';
