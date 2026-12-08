"""The dashboards and their provisioning: structure, datasource, SQL boundaries.

Offline on purpose -- no database, no Grafana. What is checked here is everything
that would otherwise only show up as a broken panel in the browser: a dashboard
without its fixed uid, a target that falls back to the default datasource, a panel
that quietly reads a table instead of a view, a threshold typed into the JSON
instead of read from ``analysis_config``, a date compared against the server's
``current_date`` (the server is UTC), or a secret committed by accident.

The SQL itself is executed for real in ``tests/test_dashboard_sql_live.py``.
"""

from __future__ import annotations

import json
import re
import unittest
from pathlib import Path

from tests import yamlmini

ROOT = Path(__file__).resolve().parent.parent
DASHBOARD_DIR = ROOT / "grafana" / "dashboards"

DATASOURCE = {"type": "grafana-postgresql-datasource", "uid": "garmin-pg"}
EXPECTED_UIDS = {"garmin-morning", "garmin-runs", "garmin-run-detail"}

#: The Phase 4 views (plus the two config tables and Phase 5's runs_overview).
#: A dashboard panel may read these and nothing else.
VIEWS = {
    "sleep_vs_baseline",
    "sleep_consistency",
    "hrv_vs_baseline",
    "daily_load",
    "training_load",
    "weekly_volume",
    "aerobic_efficiency",
    "run_hr_drift",
    "readiness_daily",
    "runs_overview",
    "analysis_config",
    "analysis_config_text",
    # Phase 7: the fitness estimate (materialized) and its per-day trend.
    "fitness_estimate",
    "fitness_trend",
    # Phase 8: the weather mapping and the heat-adjusted series.
    "per_run_weather",
    "aerobic_efficiency_adj",
    "fitness_estimate_adj",
    "fitness_trend_adj",
    # Phase 9: heart-rate zones (per run, materialized, and per week), plus the three
    # columns migration 014 appends to runs_overview.
    "run_hr_zones",
    "weekly_hr_zones",
}

#: Only the run-detail dashboard may read the run base tables
#: (docs/PHASE5_PLAN.md §11 D1).
DETAIL_ONLY = {"runs", "run_laps", "run_samples"}

#: Read by a dashboard although it is a table, not a view: no Phase 4 view exposes
#: resting heart rate, and the approved plan's resting-HR panel names this table
#: (§3.8). Keeping the exception to one named table is the point of listing it.
TABLE_ALLOWED = {"wellness_daily"}

#: Files Phase 5 adds that must never carry a secret.
PHASE5_FILES = (
    "grafana/provisioning/datasources/garmin.yml",
    "grafana/provisioning/dashboards/garmin.yml",
    "monitoring/alertmanager.yml",
    "monitoring/prometheus.yml.example",
    "ha/garmin_alerts.yaml",
)

SELECT = re.compile(r"\b(?:from|join)\s+([a-z_][a-z0-9_]*)", re.IGNORECASE)


def dashboards() -> dict[str, dict]:
    return {
        path.stem: json.loads(path.read_text(encoding="utf-8"))
        for path in sorted(DASHBOARD_DIR.glob("*.json"))
    }


def panels(document: dict):
    """Every panel, including the ones nested in rows (there are none, but be safe)."""
    for panel in document.get("panels", []):
        yield panel
        yield from panels(panel)


def targets(document: dict):
    for panel in panels(document):
        for target in panel.get("targets", []):
            yield panel, target


def sql_without_literals(sql: str) -> str:
    """The SQL with string literals and comments removed, for identifier scanning."""
    sql = re.sub(r"--[^\n]*", " ", sql)
    return re.sub(r"'(?:[^']|'')*'", " ", sql)


#: Words the FROM/JOIN regex picks up that are not relations.
NOT_RELATIONS = {"lateral"}


def relations(sql: str) -> set[str]:
    return {name.lower() for name in SELECT.findall(sql_without_literals(sql))} - NOT_RELATIONS


class DashboardShapeTests(unittest.TestCase):
    def test_the_three_dashboards_exist_with_the_fixed_identity(self):
        documents = dashboards()
        self.assertEqual(set(documents), EXPECTED_UIDS)
        for name, document in documents.items():
            with self.subTest(name):
                self.assertEqual(document["uid"], name)
                self.assertTrue(document["title"].startswith("Garmin"))
                self.assertEqual(document["timezone"], "America/Los_Angeles")
                self.assertIsInstance(document["schemaVersion"], int)
                self.assertTrue(document["panels"])

    def test_panel_ids_are_unique_within_a_dashboard(self):
        for name, document in dashboards().items():
            ids = [panel["id"] for panel in panels(document)]
            with self.subTest(name):
                self.assertEqual(len(ids), len(set(ids)), f"duplicate panel id in {name}")

    def test_every_panel_has_a_title_a_type_and_the_garmin_datasource(self):
        for name, document in dashboards().items():
            for panel in panels(document):
                with self.subTest(f"{name}/{panel.get('id')}"):
                    self.assertTrue(panel.get("title"))
                    # bargauge: the one Phase 9 panel, minutes per zone as bars.
                    self.assertIn(panel["type"], {"bargauge", "stat", "table", "timeseries"})
                    self.assertEqual(panel["datasource"], DATASOURCE)

    def test_every_target_runs_sql_on_the_garmin_datasource(self):
        seen = 0
        for name, document in dashboards().items():
            for panel, target in targets(document):
                seen += 1
                with self.subTest(f"{name}/{panel['title']}/{target.get('refId')}"):
                    self.assertEqual(target["datasource"], DATASOURCE)
                    self.assertIn(target["format"], {"time_series", "table"})
                    self.assertTrue(target.get("refId"))
                    self.assertTrue(target.get("rawSql", "").strip())
        self.assertGreaterEqual(seen, 18)

    def test_the_readiness_stat_shows_its_text_value(self):
        # A stat panel reduces numeric fields only unless reduceOptions.fields names
        # the field; readiness_daily.light is text, so without this the panel reads
        # "No data" even though the query returned a row.
        panel = next(p for p in panels(dashboards()["garmin-morning"]) if p["title"] == "Readiness")
        self.assertEqual(panel["options"]["reduceOptions"]["fields"], "/^light$/")

    def test_time_series_panels_return_a_time_column(self):
        for name, document in dashboards().items():
            for panel, target in targets(document):
                if panel["type"] != "timeseries":
                    continue
                with self.subTest(f"{name}/{panel['title']}"):
                    self.assertIn("as time", target["rawSql"].lower())


class DashboardSqlBoundaryTests(unittest.TestCase):
    def test_no_panel_sql_uses_current_date(self):
        """The Postgres server runs UTC; a panel must not ask it what day it is."""
        for name, document in dashboards().items():
            for panel, target in targets(document):
                sql = target["rawSql"].lower()
                with self.subTest(f"{name}/{panel['title']}"):
                    self.assertNotIn("current_date", sql)
                    self.assertNotIn("now()::date", sql)
                    self.assertNotIn("now() ::date", sql)

    def test_every_time_window_converts_the_date_through_the_configured_zone(self):
        """A bare date compared with the picker is UTC midnight, the day before."""
        counted = 0
        for name, document in dashboards().items():
            for panel, target in targets(document):
                if "$__timeFrom()" not in target["rawSql"]:
                    continue
                counted += 1
                with self.subTest(f"{name}/{panel['title']}"):
                    self.assertIn("at time zone analysis_tz()) between $__timeFrom() and $__timeTo()",
                                  target["rawSql"])
        self.assertGreaterEqual(counted, 7)

    def test_no_macro_argument_contains_a_parenthesis(self):
        # Grafana's macro regex takes the argument up to the FIRST ')': a call inside
        # a macro (analysis_tz()) is cut in half and the query is a syntax error.
        macro = re.compile(r"\$__\w+\(")
        for name, document in dashboards().items():
            for panel, target in targets(document):
                sql = target["rawSql"]
                for match in macro.finditer(sql):
                    argument = sql[match.end():sql.index(")", match.end())]
                    with self.subTest(f"{name}/{panel['title']}"):
                        self.assertNotIn("(", argument)

    def test_the_sixty_day_panels_get_their_window_from_the_panel_not_the_sql(self):
        for name, document in dashboards().items():
            for panel in panels(document):
                if not panel["title"].endswith("60 days"):
                    continue
                with self.subTest(f"{name}/{panel['title']}"):
                    self.assertEqual(panel.get("timeFrom"), "60d")

    def test_the_load_ratio_thresholds_come_from_the_config_table(self):
        document = dashboards()["garmin-runs"]
        panel = next(p for p in document["panels"] if p["title"] == "Load ratio (ACWR)")
        sql = panel["targets"][0]["rawSql"]
        self.assertIn("analysis_config", sql)
        self.assertIn("readiness_acwr_yellow", sql)
        self.assertIn("readiness_acwr_red", sql)

    def test_no_hardcoded_acwr_threshold_number_anywhere(self):
        def numbers(value):
            if isinstance(value, bool) or value is None:
                return
            if isinstance(value, dict):
                for item in value.values():
                    yield from numbers(item)
            elif isinstance(value, list):
                for item in value:
                    yield from numbers(item)
            elif isinstance(value, (int, float)):
                yield value

        for name, document in dashboards().items():
            with self.subTest(name):
                self.assertEqual(
                    [n for n in numbers(document) if n in (1.3, 1.5)], [],
                    "the ACWR thresholds belong in analysis_config, not in the JSON",
                )

    def test_only_views_are_read(self):
        documents = dashboards()
        for name, document in documents.items():
            allowed = VIEWS | TABLE_ALLOWED
            if name == "garmin-run-detail":
                allowed = allowed | DETAIL_ONLY
            for panel, target in targets(document):
                found = relations(target["rawSql"])
                with self.subTest(f"{name}/{panel['title']}"):
                    self.assertTrue(found, "no relation found in the SQL")
                    self.assertEqual(found - allowed, set())

    def test_the_base_tables_are_read_only_by_the_run_detail_dashboard(self):
        for name, document in dashboards().items():
            if name == "garmin-run-detail":
                continue
            for panel, target in targets(document):
                with self.subTest(f"{name}/{panel['title']}"):
                    self.assertEqual(relations(target["rawSql"]) & DETAIL_ONLY, set())


class RunsDashboardTests(unittest.TestCase):
    def setUp(self):
        self.document = dashboards()["garmin-runs"]

    def panel(self, title: str) -> dict:
        return next(p for p in self.document["panels"] if p["title"] == title)

    def test_the_recent_runs_table_reads_the_overview_view_and_the_weather(self):
        sql = self.panel("Recent runs")["targets"][0]["rawSql"]
        # Phase 8 added a left join for the temperature and dew point columns; the run
        # rows themselves still come from the overview view.
        self.assertEqual(relations(sql), {"runs_overview", "per_run_weather", "run_hr_zones"})

    def test_every_row_links_to_the_run_detail_dashboard_with_its_own_clock(self):
        defaults = self.panel("Recent runs")["fieldConfig"]["defaults"]
        url = defaults["links"][0]["url"]
        self.assertTrue(url.startswith("/d/garmin-run-detail/"))
        self.assertIn("var-activity_id=${__data.fields.activity_id}", url)
        # The dashboard time range cannot know the run, so the link carries it.
        self.assertIn("from=${__data.fields.from_ms}", url)
        self.assertIn("to=${__data.fields.to_ms}", url)


class RunDetailDashboardTests(unittest.TestCase):
    def setUp(self):
        self.document = dashboards()["garmin-run-detail"]

    def test_it_has_one_activity_variable_that_lists_recent_runs(self):
        variables = self.document["templating"]["list"]
        self.assertEqual([v["name"] for v in variables], ["activity_id"])
        variable = variables[0]
        self.assertEqual(variable["type"], "query")
        self.assertEqual(variable["datasource"], DATASOURCE)
        self.assertFalse(variable["includeAll"])
        sql = variable["query"]["query"]
        self.assertIn("runs_overview", sql)
        self.assertIn("__text", sql)
        self.assertIn("__value", sql)

    def test_every_panel_filters_on_the_variable(self):
        for panel, target in targets(self.document):
            with self.subTest(panel["title"]):
                self.assertIn("$activity_id", target["rawSql"])


class ZonePanelTests(unittest.TestCase):
    """docs/PHASE9_PLAN.md §4 — the three new panel pieces."""

    ZONE_COLOURS = {
        "Z0": "#8e8e8e",
        "Z1": "#73BF69",
        "Z2": "#FADE2A",
        "Z3": "#FF9830",
        "Z4": "#F2495C",
        "Z5": "#B877D9",
    }

    def setUp(self):
        self.runs = dashboards()["garmin-runs"]
        self.detail = dashboards()["garmin-run-detail"]

    def panel(self, document, title):
        return next(p for p in document["panels"] if p["title"] == title)

    def test_the_zone_panel_is_long_format(self):
        """Six bands in one panel means a metric column, not six queries: Grafana turns
        (time, metric, value) into one series per metric name."""
        target = self.panel(self.runs, "Time in zones")["targets"][0]
        self.assertEqual(len(self.panel(self.runs, "Time in zones")["targets"]), 1)
        sql = target["rawSql"]
        self.assertIn("as metric", sql)
        self.assertIn("as value", sql)
        self.assertIn("as time", sql)
        self.assertEqual(target["format"], "time_series")

    def test_the_bands_are_stacked_in_fixed_colours(self):
        panel = self.panel(self.runs, "Time in zones")
        self.assertEqual(panel["fieldConfig"]["defaults"]["custom"]["stacking"]["mode"], "normal")
        overrides = {
            override["matcher"]["options"]: override["properties"][0]["value"]["fixedColor"]
            for override in panel["fieldConfig"]["overrides"]
            if override["properties"][0]["id"] == "color"
        }
        self.assertEqual(overrides, self.ZONE_COLOURS)

    def test_the_zone_panel_uses_minutes(self):
        panel = self.panel(self.runs, "Time in zones")
        self.assertEqual(panel["fieldConfig"]["defaults"]["unit"], "m")

    def test_the_recent_runs_table_gains_the_effort_and_zone_columns(self):
        sql = self.panel(self.runs, "Recent runs")["targets"][0]["rawSql"]
        for header in ("RPE", "Feel", "sRPE (RPE×min)", "Z2 min", "Z4+ min"):
            with self.subTest(header):
                self.assertIn(f'"{header}"', sql)
        # Every one of them is text, so an absent value is an empty cell, not a 0.
        for column in ("r.rpe", "r.session_rpe_load", "z2.seconds", "z4.seconds"):
            with self.subTest(column):
                self.assertRegex(sql, rf"coalesce\(to_char\(round\({column}")
        self.assertIn("coalesce(r.feel_label, '')", sql)

    def test_the_zone_columns_are_the_run_s_own_minutes_not_its_week_s(self):
        """D2: both laterals filter on the row's activity_id."""
        sql = self.panel(self.runs, "Recent runs")["targets"][0]["rawSql"]
        self.assertEqual(sql.count("where z.activity_id = r.activity_id"), 2)
        self.assertNotIn("weekly_hr_zones", sql)

    def test_the_zone_columns_sum_the_bands_rather_than_counting_them(self):
        sql = self.panel(self.runs, "Recent runs")["targets"][0]["rawSql"]
        self.assertIn("sum(case when z.zone = 2 then z.seconds else 0 end)", sql)
        self.assertIn("sum(case when z.zone >= 4 then z.seconds else 0 end)", sql)

    def test_the_run_detail_zone_bars_filter_on_the_selected_activity(self):
        panel = self.panel(self.detail, "Time in zones")
        target = panel["targets"][0]
        self.assertEqual(panel["type"], "bargauge")
        self.assertEqual(target["format"], "table")
        self.assertIn("where z.activity_id = $activity_id", target["rawSql"])
        self.assertIn("sum(z.seconds) filter (where z.zone = 0)", target["rawSql"])

    def test_the_run_detail_draws_one_bar_per_zone(self):
        """A bar gauge reduces each FIELD to one value: six rows of a single `minutes`
        field drew one bar (seen on the 2026-12-04 run). One column per zone, each with
        the weekly panel's colour, is what makes six bars."""
        panel = self.panel(self.detail, "Time in zones")
        sql = panel["targets"][0]["rawSql"]
        for n in range(6):
            self.assertIn(f'as "Z{n}"', sql)
        self.assertNotIn("order by z.zone", sql)
        self.assertFalse(panel["options"]["reduceOptions"]["values"])
        weekly = self.panel(self.runs, "Time in zones")
        colour = lambda p: {o["matcher"]["options"]: o["properties"][0]["value"]["fixedColor"]
                            for o in p["fieldConfig"]["overrides"]}
        self.assertEqual(colour(panel), colour(weekly))

    def test_the_run_detail_bars_show_one_decimal(self):
        """0.3 min, not 0.300: the SQL already rounds to one place, and a bar that
        disagrees with the table beside it reads as a different number."""
        panel = self.panel(self.detail, "Time in zones")
        self.assertEqual(panel["fieldConfig"]["defaults"]["decimals"], 1)

    def test_the_run_detail_bars_are_horizontal_and_start_at_zero(self):
        panel = self.panel(self.detail, "Time in zones")
        self.assertEqual(panel["options"]["orientation"], "horizontal")
        self.assertEqual(panel["fieldConfig"]["defaults"]["unit"], "m")
        self.assertEqual(panel["fieldConfig"]["defaults"]["min"], 0)


class ProvisioningTests(unittest.TestCase):
    def test_the_datasource_is_provisioned_without_a_password(self):
        datasource = yamlmini.load(ROOT / "grafana/provisioning/datasources/garmin.yml")
        self.assertEqual(datasource["apiVersion"], 1)
        (entry,) = datasource["datasources"]
        self.assertEqual(entry["uid"], "garmin-pg")
        self.assertEqual(entry["type"], "grafana-postgresql-datasource")
        self.assertEqual(entry["url"], "192.168.0.227:5433")
        self.assertEqual(entry["user"], "grafana_ro")
        self.assertIs(entry["editable"], False)
        self.assertIs(entry["isDefault"], False)
        self.assertEqual(entry["jsonData"]["database"], "garmin")
        self.assertEqual(entry["jsonData"]["sslmode"], "disable")
        self.assertNotIn("database", entry, "the top-level key is deprecated")
        self.assertEqual(entry["secureJsonData"]["password"],
                         "$GARMIN_GRAFANA_RO_PASSWORD")

    def test_the_dashboard_provider_reads_the_mounted_path(self):
        provider = yamlmini.load(ROOT / "grafana/provisioning/dashboards/garmin.yml")
        (entry,) = provider["providers"]
        self.assertEqual(entry["folder"], "Garmin")
        self.assertIs(entry["allowUiUpdates"], False)
        self.assertEqual(entry["options"]["path"], "/etc/grafana/dashboards")
        self.assertIs(entry["options"]["foldersFromFilesStructure"], False)


class AlertingConfigTests(unittest.TestCase):
    def setUp(self):
        self.config = yamlmini.load(ROOT / "monitoring/alertmanager.yml")

    def test_the_webhook_url_comes_from_a_file_not_from_this_file(self):
        (receiver,) = self.config["receivers"]
        (webhook,) = receiver["webhook_configs"]
        self.assertIn("url_file", webhook)
        self.assertNotIn("url", webhook)
        self.assertIs(webhook["send_resolved"], True)
        self.assertTrue(webhook["url_file"].startswith("/etc/alertmanager/secrets/"))

    def test_one_route_to_the_one_receiver_grouped_by_alertname(self):
        route = self.config["route"]
        names = [receiver["name"] for receiver in self.config["receivers"]]
        self.assertIn(route["receiver"], names)
        self.assertEqual(route["group_by"], ["alertname"])
        self.assertNotIn("routes", route)

    def test_the_repeat_interval_is_hours_not_minutes(self):
        def minutes(text: str) -> int:
            amount, unit = int(text[:-1]), text[-1]
            return amount * {"s": 1, "m": 60, "h": 3600, "d": 86400}[unit] // 60

        route = self.config["route"]
        self.assertGreaterEqual(minutes(route["repeat_interval"]), 6 * 60)
        self.assertLessEqual(minutes(route["group_interval"]), 5)

    def test_the_prometheus_example_wires_the_alertmanager_and_the_rules(self):
        config = yamlmini.load(ROOT / "monitoring/prometheus.yml.example")
        managers = config["alerting"]["alertmanagers"]
        targets = managers[0]["static_configs"][0]["targets"]
        self.assertEqual(targets, ["alertmanager:9093"])
        self.assertIn("/etc/prometheus/garmin-rules.yml", config["rule_files"])
        jobs = {job["job_name"] for job in config["scrape_configs"]}
        self.assertIn("garmin", jobs)


class SecretTests(unittest.TestCase):
    def test_no_secret_is_committed(self):
        for name in PHASE5_FILES:
            text = (ROOT / name).read_text(encoding="utf-8")
            with self.subTest(name):
                for match in re.finditer(r"(?im)^\s*(?:password|GF_ADMIN_PASSWORD)\s*:\s*(\S+)",
                                         text):
                    self.assertTrue(
                        match.group(1).startswith("$"),
                        f"{name}: a literal password is committed",
                    )
                self.assertIsNone(
                    re.search(r"/api/webhook/[0-9a-zA-Z_-]{16,}", text),
                    f"{name}: a real webhook id is committed",
                )
                self.assertNotIn("GARMIN_GRAFANA_RO_PASSWORD: ", text)

    def test_the_ha_automation_id_is_a_placeholder(self):
        automation = yamlmini.load(ROOT / "ha/garmin_alerts.yaml")
        self.assertEqual(automation["trigger"][0]["webhook_id"],
                         "REPLACE_WITH_WEBHOOK_ID")


class MigrationTests(unittest.TestCase):
    def test_the_overview_view_is_granted_to_grafana_ro(self):
        sql = (ROOT / "migrations/007_runs_overview.sql").read_text(encoding="utf-8")
        self.assertRegex(sql, r"create or replace view runs_overview as")
        self.assertRegex(
            sql, r"grant select on runs_overview to grafana_ro;",
            "the dashboards read as grafana_ro; without the grant the panel is empty",
        )
        self.assertIn("comment on view runs_overview", sql)
        for column in ("activity_id", "local_date", "distance_km", "avg_pace_s_per_km",
                       "avg_hr_bpm", "activity_training_load", "drift_pct"):
            self.assertIn(f"comment on column runs_overview.{column}", sql)


if __name__ == "__main__":
    unittest.main()


class HeatSeriesTests(unittest.TestCase):
    """The two Phase 8 panels: long format, and a gate that can hide a series."""

    def panel(self, title: str) -> dict:
        for panel in dashboards()["garmin-runs"]["panels"]:
            if panel["title"] == title:
                return panel
        raise AssertionError(f"no panel {title!r}")

    def test_the_efficiency_panel_plots_observed_and_adjusted_in_long_format(self):
        sql = self.panel("Easy-run efficiency")["targets"][0]["rawSql"]
        self.assertIn("'observed'", sql)
        self.assertIn("'heat-adjusted'", sql)
        # long format: three columns, (time, metric, value)
        self.assertIn("as metric", sql)
        self.assertIn("as value", sql)
        self.assertIn("union all", sql)
        self.assertIn("gate_on", sql)      # the adjusted half is conditional
        self.assertIn("aerobic_efficiency_adj", sql)

    def test_the_fitness_panel_plots_all_three_series(self):
        sql = self.panel("Fitness estimate (VO₂, est.)")["targets"][0]["rawSql"]
        for series in ("'per run (est.)'", "'per run, heat-adjusted (est.)'", "'28-day median'"):
            self.assertIn(series, sql)
        self.assertIn("fitness_estimate_adj", sql)
        self.assertIn("fitness_trend_adj", sql)

    def test_no_macro_call_is_wrapped_around_a_function(self):
        # Grafana ends a macro argument at the first ')': every time filter here must
        # be the bare '(expr) between $__timeFrom() and $__timeTo()' shape.
        for title in ("Easy-run efficiency", "Fitness estimate (VO₂, est.)"):
            sql = self.panel(title)["targets"][0]["rawSql"]
            self.assertNotIn("$__timeFilter", sql)
            self.assertIn("between $__timeFrom() and $__timeTo()", sql)

    def test_the_recent_runs_table_shows_weather_as_rounded_text(self):
        panel = self.panel("Recent runs")
        sql = panel["targets"][0]["rawSql"]
        self.assertIn('as "°C"', sql)
        self.assertIn('as "dew °C"', sql)
        # text, not a number: an run without weather shows an empty cell, not a 0
        self.assertIn("to_char(round(w.temperature_c)::numeric", sql)
        self.assertIn("to_char(round(w.dew_point_c)::numeric", sql)
        self.assertIn("left join per_run_weather w", sql)
