-- 002_grafana_ro.sql -- read-only role for Grafana on .244.
--
-- No password here on purpose: `python -m collector migrate` sets it from
-- GRAFANA_RO_PASSWORD after this file has been applied, so the secret never
-- lives in a SQL file, in this repository, or in a log line.

do $$
begin
    if not exists (select 1 from pg_roles where rolname = 'grafana_ro') then
        create role grafana_ro login;              -- password applied by `collector migrate`
    end if;
end
$$;

do $$
begin
    execute format('grant connect on database %I to grafana_ro', current_database());
end
$$;

grant usage on schema public to grafana_ro;
grant select on all tables in schema public to grafana_ro;

-- Tables and views created later (Phase 4's views included: ON TABLES covers
-- views) are readable by grafana_ro without another migration.
-- No `for role` clause: this applies to the role running migrate, which is the
-- owner (garmin) that will also create the tables.
alter default privileges in schema public grant select on tables to grafana_ro;
