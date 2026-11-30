-- 011_strain.sql -- "strain signs": resting HR up, HRV down and breathing up, together.
--
-- Checked on real data on 2026-11-30 before it was built: the three signals move
-- together on illness, but also on travel, holidays and hard
-- efforts, and they arrived WITH the first symptoms, not before. So this is a
-- strain signal, not an illness predictor, and it is worded that way. With these
-- thresholds it fired in about 14 clusters over 3.4 years (about four a year),
-- including 13 Nov 2026, the long Feb 2026 cluster and 28 Nov 2026.

insert into analysis_config (key, value, description) values
    ('strain_rhr_up_bpm', 5,
     'Strain: resting HR at least this many bpm above its own median of the previous '
     'strain_norm_days days'),
    ('strain_hrv_z_max', -1.4,
     'Strain: last night''s HRV at most this many SD from its 60-day baseline '
     '(hrv_vs_baseline mean and SD)'),
    ('strain_resp_up', 1,
     'Strain: sleeping breathing rate at least this many breaths/min above its own '
     'median of the previous strain_norm_days days'),
    ('strain_norm_days', 28,
     'Strain: length of the window (days before today) the resting-HR and '
     'breathing medians are taken over'),
    ('strain_min_days', 14,
     'Strain: the medians need at least this many days with a value in the window, '
     'else the day is not rated')
on conflict (key) do nothing;

create or replace view strain_daily as
with base as (
    select w.date,
           w.resting_hr_bpm::numeric           as rhr,
           s.avg_respiration_per_min::numeric  as resp
      from wellness_daily w
      left join sleep_daily s using (date)
),
cfg as (
    select analysis_cfg('strain_norm_days')::int as norm_days,
           analysis_cfg('strain_min_days')       as min_days,
           analysis_cfg('strain_rhr_up_bpm')     as rhr_up_min,
           analysis_cfg('strain_hrv_z_max')      as hrv_z_max,
           analysis_cfg('strain_resp_up')        as resp_up_min
),
normed as (
    select b.date, b.rhr, b.resp,
           (select percentile_cont(0.5) within group (order by x.rhr)
              from base x where x.date between b.date - c.norm_days and b.date - 1)  as rhr_norm,
           (select count(x.rhr)
              from base x where x.date between b.date - c.norm_days and b.date - 1)  as rhr_days,
           (select percentile_cont(0.5) within group (order by x.resp)
              from base x where x.date between b.date - c.norm_days and b.date - 1)  as resp_norm,
           (select count(x.resp)
              from base x where x.date between b.date - c.norm_days and b.date - 1)  as resp_days
      from base b, cfg c
)
select n.date,
       n.rhr                                                    as resting_hr_bpm,
       n.rhr_norm                                               as resting_hr_norm_bpm,
       case when n.rhr_days >= c.min_days then n.rhr - n.rhr_norm::numeric end
                                                                as resting_hr_up_bpm,
       (h.last_night_avg_ms - h.base_mean_ms) / nullif(h.base_sd_ms, 0)
                                                                as hrv_z,
       n.resp                                                   as respiration_per_min,
       n.resp_norm                                              as respiration_norm_per_min,
       case when n.resp_days >= c.min_days then n.resp - n.resp_norm::numeric end
                                                                as respiration_up_per_min,
       coalesce(
           n.rhr_days  >= c.min_days
           and n.resp_days >= c.min_days
           and n.rhr  - n.rhr_norm::numeric  >= c.rhr_up_min
           and (h.last_night_avg_ms - h.base_mean_ms) / nullif(h.base_sd_ms, 0) <= c.hrv_z_max
           and n.resp - n.resp_norm::numeric >= c.resp_up_min,
           false)                                               as strained
  from normed n
  cross join cfg c
  left join hrv_vs_baseline h using (date);

comment on view strain_daily is
    'One row per wellness day: resting HR and sleeping breathing rate against their own '
    'median of the previous strain_norm_days days, HRV as SD from hrv_vs_baseline, and '
    'strained = all three past their analysis_config thresholds. A strain signal (illness, '
    'travel, alcohol, short sleep, hard efforts), not an illness predictor: on the one '
    'confirmed illness it arrived with the first symptoms, not before.';
comment on column strain_daily.resting_hr_up_bpm is
    'resting_hr_bpm minus resting_hr_norm_bpm; NULL with fewer than strain_min_days values in the window';
comment on column strain_daily.hrv_z is
    '(last_night_avg_ms - base_mean_ms) / base_sd_ms from hrv_vs_baseline';
comment on column strain_daily.respiration_up_per_min is
    'respiration_per_min minus respiration_norm_per_min; NULL with fewer than strain_min_days values in the window';
comment on column strain_daily.strained is
    'resting_hr_up_bpm >= strain_rhr_up_bpm AND hrv_z <= strain_hrv_z_max AND '
    'respiration_up_per_min >= strain_resp_up, each with enough history; false otherwise';
