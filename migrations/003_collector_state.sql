-- 003_collector_state.sql -- scheduler state and counter mirrors.
--
-- One enforced row. `last_successful_sync_date` is what `collector run` uses to
-- close the gap after an outage: the next cycle re-reads from just before it
-- (bounded by the 62-day cap in collector/runcycle.py).
--
-- The counter columns mirror the Prometheus counters, so a restart does not
-- reset them back to zero: `serve` re-applies them with counter.inc(stored) at
-- startup and writes the absolute value back after every cycle. Writes use
-- GREATEST(), so two processes (the scheduler plus a manual `run`) can never
-- move a counter backwards.
--
-- `last_run_success_at` is the same story for a *gauge*: a label-less Gauge is
-- exported as 0 the moment it is created, so `garmin_last_run_success_timestamp_
-- seconds` would read 1970 after a restart until the first cycle finished. It is
-- restored from here at startup instead. Only a truly fresh install reads 0.
create table collector_state (
    singleton                boolean     primary key default true,
    last_successful_sync_date date,
    last_run_success_at      timestamptz,
    sync_failures            bigint      not null default 0,
    normalize_failures       bigint      not null default 0,
    state_failures           bigint      not null default 0,
    files_failed             bigint      not null default 0,
    api_requests             bigint      not null default 0,
    slots_skipped            bigint      not null default 0,
    updated_at               timestamptz not null default now(),
    constraint collector_state_singleton check (singleton)
);

comment on table collector_state is
    'Exactly one row. Scheduler state (last successful sync date) plus the '
    'Prometheus counter mirrors, so counters survive a container restart.';
comment on column collector_state.last_successful_sync_date is
    'Newest date whose sync range was requested without a single failed file; '
    'collector run re-reads from one day before it after an outage';
comment on column collector_state.last_run_success_at is
    'End of the last cycle with no fatal error in any stage. Persisted because a '
    'prometheus_client Gauge starts at 0, not at "absent": without this, every '
    'scheduler restart would look like a 6-hour outage to GarminCollectorStale';
comment on column collector_state.sync_failures is
    'Mirror of garmin_run_failures_total{stage="sync"}';
comment on column collector_state.normalize_failures is
    'Mirror of garmin_run_failures_total{stage="normalize"}';
comment on column collector_state.state_failures is
    'Mirror of garmin_run_failures_total{stage="state"} (the database itself was unusable)';
comment on column collector_state.files_failed is
    'Mirror of garmin_files_failed_total';
comment on column collector_state.api_requests is
    'Mirror of garmin_api_requests_total';
comment on column collector_state.slots_skipped is
    'Mirror of garmin_slots_skipped_total (scheduled cycles that overran their slot)';
