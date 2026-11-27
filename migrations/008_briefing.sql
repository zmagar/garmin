-- 008_briefing.sql -- the briefing log: one row per local date, and the claim guard.
--
-- The morning briefing is sent at most once per local day. This table is the
-- record of what was sent (and, if nothing was, why), and it doubles as the
-- once-per-day lock: `insert ... on conflict (date) do update ... where status <>
-- 'sent' returning attempts` claims an attempt atomically, so two callers cannot
-- both send even if they somehow both hold the collector lock.
--
-- `date` is the LOCAL date (`(now() at time zone analysis_tz())::date`), the same
-- day readiness_daily uses, so "one briefing per day" and "today's readiness"
-- cannot disagree.
create table briefing_log (
    date       date        primary key,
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
    constraint briefing_log_status
        check (status in ('sending', 'sent', 'failed', 'gave_up')),
    constraint briefing_log_source
        check (source is null or source in ('template', 'llm'))
);

comment on table briefing_log is
    'One row per local date: the morning briefing that was sent (status=sent) or '
    'the reason none was (failed with error, or gave_up after the last attempt). '
    'The row is also the once-per-day lock: only a row whose status is not sent '
    'can be claimed again.';
comment on column briefing_log.date is
    'The local date the briefing is FOR, from analysis_tz() -- not the server date.';
comment on column briefing_log.status is
    'sending while the push is in flight, sent on HTTP 200, failed on anything '
    'else, gave_up when the window closed with only failed attempts.';
comment on column briefing_log.source is
    'template (the deterministic text) or llm (the model rewrote it and the number '
    'check accepted it). Null while sending.';
comment on column briefing_log.sent_at is
    'When the successful push returned. garmin_last_briefing_timestamp_seconds is '
    'restored from max(sent_at) at startup: a label-less Gauge reads 0, not '
    '"absent", and 0 would fire GarminBriefingMissed on every restart.';
comment on column briefing_log.body is
    'The text that was sent, newline separated. Health data: never logged above '
    'DEBUG, and deliberately not readable by grafana_ro.';
comment on column briefing_log.llm_model is
    'The Ollama model used, when source=llm.';
comment on column briefing_log.llm_ms is
    'How long the Ollama call took, in milliseconds; the restore source for '
    'garmin_briefing_llm_duration_seconds.';
comment on column briefing_log.attempts is
    'How many times this date was claimed. Makes "retried at the next 15-minute '
    'slot, then gave up" visible in the table instead of only in the logs.';
comment on column briefing_log.error is
    'The failure, as a short token: http:500, timeout, conn, llm:number, '
    'llm:light, llm:length, llm:empty, llm:timeout -- never a response body.';

-- 002 granted grafana_ro SELECT on *future* tables in public (alter default
-- privileges). The briefing log is delivery bookkeeping, and its body column is
-- health data; the numbers Grafana needs are on /metrics and the facts are in
-- readiness_daily. So the default grant is taken back explicitly.
revoke select on briefing_log from grafana_ro;
