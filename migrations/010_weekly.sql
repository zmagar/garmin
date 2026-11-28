-- 010_weekly.sql -- the weekly summary log: one row per ISO week, and the claim guard.
--
-- The Sunday-evening summary is sent at most once per ISO week. This table is both
-- the record of what was sent and the once-per-week lock, exactly as briefing_log
-- is for the morning: `insert ... on conflict (week_start) do update ... where
-- status <> 'sent' returning attempts` claims an attempt atomically, so two callers
-- cannot both send.
--
-- `week_start` is the MONDAY of the week the summary is about -- the ISO week that
-- is ending on the Sunday it is sent. It is a LOCAL date
-- ((now() at time zone analysis_tz())::date minus the weekday offset), the same
-- clock readiness_daily and weekly_volume use, so "the week that just ended" cannot
-- mean something different in two places.
create table weekly_log (
    week_start date        primary key,
    status     text        not null,
    source     text,
    sent_at    timestamptz,
    title      text,
    body       text,
    llm_model  text,
    llm_ms     integer,
    attempts   smallint    not null default 0,
    error      text,
    updated_at timestamptz not null default now(),
    constraint weekly_log_status
        check (status in ('sending', 'sent', 'failed', 'gave_up')),
    constraint weekly_log_source
        check (source is null or source in ('template', 'llm'))
);

comment on table weekly_log is
    'One row per ISO week (keyed by its Monday): the weekly summary that was sent '
    '(status=sent) or the reason none was (failed with error, or gave_up after the '
    'last attempt). The row is also the once-per-week lock.';
comment on column weekly_log.week_start is
    'The Monday of the ISO week the summary covers, as a local date from '
    'analysis_tz(). Sunday 2026-11-22 is week_start 2026-11-16.';
comment on column weekly_log.status is
    'sending while the push is in flight, sent on HTTP 200, failed on anything else, '
    'gave_up when the window closed with only failed attempts.';
comment on column weekly_log.source is
    'template (the deterministic text) or llm (the model rewrote it and the number '
    'check accepted it). Null while sending.';
comment on column weekly_log.sent_at is
    'When the successful push returned. garmin_last_weekly_timestamp_seconds is '
    'restored from max(sent_at) at startup: a label-less Gauge reads 0, not '
    '"absent", and 0 would fire GarminWeeklyMissed on every restart.';
comment on column weekly_log.body is
    'The text that was sent, newline separated. Health data: never logged above '
    'DEBUG, and deliberately not readable by grafana_ro.';
comment on column weekly_log.llm_model is
    'The Ollama model used, when source=llm.';
comment on column weekly_log.llm_ms is
    'How long the Ollama call took, in milliseconds; the restore source for '
    'garmin_weekly_llm_duration_seconds.';
comment on column weekly_log.attempts is
    'How many times this week was claimed. Makes "retried at the next 15-minute slot, '
    'then gave up" visible in the table instead of only in the logs.';
comment on column weekly_log.error is
    'The failure, as a short token: http:500, timeout, conn, llm:number, '
    'llm:length, llm:empty, llm:timeout -- never a response body.';

-- 002 granted grafana_ro SELECT on *future* tables in public (alter default
-- privileges). The weekly log is delivery bookkeeping and its body column is health
-- data, so the default grant is taken back explicitly, as it was for briefing_log.
revoke select on weekly_log from grafana_ro;
