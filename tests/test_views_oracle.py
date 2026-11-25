"""The views against ~940 days of generated data, recomputed independently in Python.

Two halves, both from ``docs/reference/`` (kept as the reference implementation):

* :func:`generate` — a fixed seed and the edge cases that break date and window
  logic: bedtimes on both sides of midnight, 23:xx local workouts that fall on the
  next UTC day, missing nights, missing stage breakdowns, activities with no
  training load, treadmill runs, and samples with a NULL or a zero speed.
* :func:`recompute` — every rule from ``docs/PHASE4_PLAN.md`` §4 written a second
  time, in Python, with no SQL in common. If a view and this disagree, one of them
  is wrong and the diff says which row and column.

``tests/test_views_live.py`` is the companion: small fixtures with hand-computed
numbers, which tell you *why* a formula is wrong rather than just that it is.

The data is loaded once per class (``truncate = False``) because 200k sample rows
are worth keeping across the nine assertions; the class owns its scratch database,
so nothing else sees it.
"""

from __future__ import annotations

import random
import statistics as st
import unittest
from dataclasses import replace
from datetime import date, datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal
from zoneinfo import ZoneInfo

from collector import db
from tests.livedb import LiveDatabaseCase, connect

LA = ZoneInfo("America/Los_Angeles")
UTC = ZoneInfo("UTC")

#: The reference fixture: 2024-04-29 .. 2026-11-24, about 940 days.
SEED = 7
FIRST_DAY = date(2024, 4, 29)
LAST_DAY = date(2026, 11, 24)

#: Thresholds as shipped (``migrations/004_analysis_config.sql``); the oracle reads
#: the same numbers from the table first, so a config change cannot silently
#: invalidate this test.
DEFAULTS = {
    "easy_run_max_avg_hr": 150.0,
    "easy_run_min_duration_s": 1200.0,
    "ae_window_days": 28.0,
    "ae_min_runs": 3.0,
    "sleep_baseline_nights": 28.0,
    "sleep_consistency_nights": 14.0,
    "min_baseline_nights": 14.0,
    "hrv_baseline_nights": 60.0,
    "hrv_week_nights": 7.0,
    "readiness_hrv_yellow_sd": 1.0,
    "readiness_hrv_red_sd": 2.0,
    "readiness_sleep_ok_ratio": 0.90,
    "readiness_sleep_red_ratio": 0.75,
    "readiness_acwr_yellow": 1.3,
    "readiness_acwr_red": 1.5,
    "readiness_acwr_min_chronic": 15.0,
    "hr_drift_min_duration_s": 1200.0,
}


# --------------------------------------------------------------------------
# the fixture
# --------------------------------------------------------------------------


def generate(seed: int = SEED, first: date = FIRST_DAY, last: date = LAST_DAY) -> dict:
    """Build the fixture rows. Deterministic: the same seed gives the same data."""
    rng = random.Random(seed)
    sleep: list[dict] = []
    hrv: list[dict] = []
    activities: list[dict] = []
    runs: list[dict] = []
    samples: list[tuple] = []
    activity_id = 10**10
    day = first
    while day <= last:
        if rng.random() > 0.04:  # ~4% of nights missing
            bed_minutes = rng.randint(-120, 150)  # 22:00 .. 02:30, either side of midnight
            bed_local = datetime.combine(day, time(0, 0)) + timedelta(minutes=bed_minutes)
            total = rng.randint(5 * 3600, 9 * 3600)
            awake = rng.randint(300, 2400)
            bed = bed_local.replace(tzinfo=LA)
            wake = bed + timedelta(seconds=total + awake)
            deep = rng.randint(2400, 7200) if rng.random() > 0.05 else None
            rem = rng.randint(3600, 9000) if deep is not None else None
            sleep.append(
                {
                    "date": wake.astimezone(LA).date(),
                    "bedtime": bed.astimezone(UTC),
                    "wake_time": wake.astimezone(UTC),
                    "total_s": total,
                    "deep_s": deep,
                    "rem_s": rem,
                }
            )
        if rng.random() > 0.06:
            hrv.append({"date": day, "last_night_avg_ms": round(rng.gauss(40, 6), 1)})
        for _ in range(rng.choice([0, 0, 1, 1, 1, 2])):
            activity_id += 1
            kind = rng.choice(["running", "running", "treadmill_running", "road_biking", "elliptical"])
            hour = rng.choice([6, 7, 12, 17, 18, 21, 23])  # 23:xx crosses UTC midnight
            start_local = datetime.combine(day, time(hour, rng.randint(0, 59)))
            duration = rng.randint(900, 4800)
            load = round(rng.uniform(10, 180), 1) if rng.random() > 0.03 else None
            hr = rng.randint(120, 165)
            activities.append(
                {
                    "id": activity_id,
                    "type": kind,
                    "start": start_local.replace(tzinfo=LA).astimezone(UTC),
                    "local": start_local,
                    "duration": duration,
                    "load": load,
                }
            )
            if "running" in kind:
                speed = round(rng.uniform(2.3, 3.4), 3)
                moving = duration - rng.randint(0, 120)
                indoor = kind == "treadmill_running"
                runs.append(
                    {
                        "id": activity_id,
                        "type": kind,
                        "indoor": indoor,
                        "start": start_local.replace(tzinfo=LA).astimezone(UTC),
                        "local": start_local,
                        "duration": duration,
                        "moving": moving,
                        "distance": round(speed * duration, 1),
                        "hr": hr,
                        "speed": speed,
                    }
                )
                if rng.random() < 0.35:
                    for index in range(duration // 5 + 1):
                        t_s = index * 5
                        speed_sample = (
                            None
                            if rng.random() < 0.02
                            else (
                                0.0
                                if rng.random() < 0.02
                                else round(speed + rng.uniform(-0.3, 0.3) - 0.2 * t_s / duration, 3)
                            )
                        )
                        hr_sample = (
                            None
                            if rng.random() < 0.02
                            else int(hr - 8 + 14 * t_s / duration + rng.randint(-3, 3))
                        )
                        samples.append((activity_id, t_s, hr_sample, speed_sample))
        day += timedelta(days=1)
    return {"sleep": sleep, "hrv": hrv, "activities": activities, "runs": runs, "samples": samples}


# --------------------------------------------------------------------------
# the oracle: the plan's rules, in Python, with no SQL in common
# --------------------------------------------------------------------------


def noon_minutes(moment: datetime) -> float:
    """Minutes after local noon, in [0, 1440). Whole minutes, like the SQL."""
    local = moment.astimezone(LA)
    return float((local.hour * 60 + local.minute - 720) % 1440)


def noon_delta(a: float, b: float) -> float:
    return float(((a - b + 720) % 1440) - 720)


def median(values: list[float]) -> float | None:
    return float(st.median(values)) if values else None


def sql_round(value: float, digits: int = 0) -> Decimal:
    """PostgreSQL's ``round(numeric, digits)``: half away from zero."""
    return Decimal(str(value)).quantize(Decimal(1).scaleb(-digits), rounding=ROUND_HALF_UP)


def _sleep_rows(data: dict) -> list[dict]:
    """One row per wake date, first insertion wins (the table's primary key)."""
    by_date: dict[date, dict] = {}
    for row in data["sleep"]:
        by_date.setdefault(row["date"], row)
    return [by_date[day] for day in sorted(by_date)]


def _baseline(previous: list, key, nights: int, minimum: int):
    window = previous[-nights:] if nights else []
    values = [item[key] for item in window if item.get(key) is not None]
    return median(values) if len(values) >= minimum else None


def recompute(data: dict, config: dict | None = None, today: date | None = None) -> dict:
    """Everything the nine views should say, from the plan's written rules."""
    cfg = dict(DEFAULTS)
    if config:
        cfg.update(config)
    today = today or datetime.now(LA).date()
    minimum = int(cfg["min_baseline_nights"])
    nights = _sleep_rows(data)
    for night in nights:
        night["_deep_rem"] = (
            night["deep_s"] + night["rem_s"]
            if night["deep_s"] is not None and night["rem_s"] is not None
            else None
        )
        night["_bed"] = noon_minutes(night["bedtime"])

    # -- sleep_vs_baseline -------------------------------------------------
    sleep_expected: dict[date, dict] = {}
    for index, night in enumerate(nights):
        previous = nights[max(0, index - int(cfg["sleep_baseline_nights"])):index]
        deep_rem = night["_deep_rem"]
        base_total = _baseline(previous, "total_s", int(cfg["sleep_baseline_nights"]), minimum)
        base_deep = _baseline(previous, "_deep_rem", int(cfg["sleep_baseline_nights"]), minimum)
        base_bed = _baseline(previous, "_bed", int(cfg["sleep_baseline_nights"]), minimum)
        bed = noon_minutes(night["bedtime"])
        sleep_expected[night["date"]] = {
            "total_s": night["total_s"],
            "deep_rem_s": deep_rem,
            "nights_in_baseline": len(previous),
            "baseline_total_s": base_total,
            "total_ratio": (night["total_s"] / base_total) if base_total else None,
            "baseline_deep_rem_s": base_deep,
            "deep_rem_ratio": (deep_rem / base_deep) if base_deep and deep_rem is not None else None,
            "bed_offset_min": bed,
            "baseline_bed_offset_min": base_bed,
            "bed_offset_delta_min": noon_delta(bed, base_bed) if base_bed is not None else None,
        }

    # -- sleep_consistency -------------------------------------------------
    consistency_expected: dict[date, dict] = {}
    for index, night in enumerate(nights):
        window = nights[max(0, index - int(cfg["sleep_consistency_nights"]) + 1):index + 1]
        # The SQL gates each column on its own non-null count (count(p.bed_offset_min)),
        # so a night without a bedtime must not prop up the wake-time spread.
        bed = [noon_minutes(row["bedtime"]) for row in window if row["bedtime"] is not None]
        wake = [noon_minutes(row["wake_time"]) for row in window if row["wake_time"] is not None]
        consistency_expected[night["date"]] = {
            "nights": len(window),
            "bed_mean_offset_min": st.mean(bed) if len(bed) >= minimum else None,
            "bed_sd_min": st.stdev(bed) if len(bed) >= minimum and len(bed) > 1 else None,
            "wake_mean_offset_min": st.mean(wake) if len(wake) >= minimum else None,
            "wake_sd_min": st.stdev(wake) if len(wake) >= minimum and len(wake) > 1 else None,
        }

    # -- hrv_vs_baseline ---------------------------------------------------
    hrv_rows = sorted(data["hrv"], key=lambda row: row["date"])
    hrv_index = {row["date"]: row for row in hrv_rows}
    hrv_expected: dict[date, dict] = {}
    for index, row in enumerate(hrv_rows):
        # The SQL filters `last_night_avg_ms is not null` *inside* the subquery, before
        # the LIMIT, so a night without a value pulls in an older one instead of
        # shortening the window.
        week_values = [item["last_night_avg_ms"] for item in hrv_rows[:index + 1]
                       if item["last_night_avg_ms"] is not None]
        base_values = [item["last_night_avg_ms"] for item in hrv_rows[:index]
                       if item["last_night_avg_ms"] is not None]
        week = week_values[-int(cfg["hrv_week_nights"]):]
        base = base_values[-int(cfg["hrv_baseline_nights"]):]
        ok = len(base) >= minimum
        mean = st.mean(base) if ok else None
        sd = st.stdev(base) if ok and len(base) > 1 else None
        value = row["last_night_avg_ms"]
        if sd is None:
            band = None
        elif value < mean - cfg["readiness_hrv_red_sd"] * sd:
            band = "red"
        elif value < mean - cfg["readiness_hrv_yellow_sd"] * sd:
            band = "yellow"
        else:
            band = "green"
        hrv_expected[row["date"]] = {
            "last_night_avg_ms": value,
            "week_mean_ms": st.mean(week),
            "week_nights": len(week),
            "base_mean_ms": mean,
            "base_sd_ms": sd,
            "nights_in_baseline": len(base),
            "band": band,
        }

    # -- daily_load / training_load ---------------------------------------
    per_day: dict[date, dict] = {}
    for activity in data["activities"]:
        slot = per_day.setdefault(activity["local"].date(), {"count": 0, "loads": []})
        slot["count"] += 1
        if activity["load"] is not None:
            slot["loads"].append(activity["load"])
    if per_day:
        first_day = min(per_day)
        last_day = max(max(per_day), today)
        days = [first_day + timedelta(days=n) for n in range((last_day - first_day).days + 1)]
        loads = [float(sum(per_day[d]["loads"])) if d in per_day else 0.0 for d in days]
    else:
        days = []
        loads = []

    daily_expected: dict[date, dict] = {}
    load_expected: dict[date, dict] = {}
    for index, day in enumerate(days):
        slot = per_day.get(day, {"count": 0, "loads": []})
        daily_expected[day] = {
            "activity_count": slot["count"],
            "load_total": float(sum(slot["loads"])),
            "load_missing_count": slot["count"] - len(slot["loads"]),
        }
        acute_window = loads[max(0, index - 6):index + 1]
        chronic_window = loads[max(0, index - 27):index + 1]
        acute = st.mean(acute_window)
        chronic = st.mean(chronic_window)
        load_expected[day] = {
            "load_total": loads[index],
            "acute_load": acute,
            "chronic_load": chronic,
            "days_in_window": len(chronic_window),
            "acwr": (acute / chronic) if len(chronic_window) >= 28 and chronic > 0 else None,
        }

    # -- weekly_volume -----------------------------------------------------
    weekly_expected: dict[date, dict] = {}
    for run in data["runs"]:
        local_day = run["local"].date()
        week_start = local_day - timedelta(days=local_day.weekday())
        slot = weekly_expected.setdefault(
            week_start,
            {"runs": 0, "distance_km": 0.0, "moving_time_s": 0.0,
             "outdoor_km": 0.0, "treadmill_km": 0.0},
        )
        slot["runs"] += 1
        slot["distance_km"] += run["distance"] / 1000
        slot["moving_time_s"] += run["moving"]
        slot["treadmill_km" if run["indoor"] else "outdoor_km"] += run["distance"] / 1000
    for week_start, slot in weekly_expected.items():
        slot["iso_year"] = week_start.isocalendar()[0]
        slot["iso_week"] = week_start.isocalendar()[1]

    # -- aerobic_efficiency ------------------------------------------------
    easy = sorted(
        [
            run for run in data["runs"]
            if not run["indoor"]
            and run["hr"] <= cfg["easy_run_max_avg_hr"]
            and run["moving"] >= cfg["easy_run_min_duration_s"]
        ],
        key=lambda run: (run["local"], run["id"]),
    )
    aerobic_expected: dict[int, dict] = {}
    for run in easy:
        local_day = run["local"].date()
        value = run["speed"] * 60 / run["hr"]
        window = [
            other["speed"] * 60 / other["hr"]
            for other in easy
            if local_day - timedelta(days=int(cfg["ae_window_days"])) < other["local"].date() <= local_day
        ]
        aerobic_expected[run["id"]] = {
            "m_per_min_per_bpm": value,
            "runs_in_window": len(window),
            "rolling_median_m_per_min_per_bpm": (
                median(window) if len(window) >= cfg["ae_min_runs"] else None
            ),
        }

    # -- run_hr_drift ------------------------------------------------------
    samples_by_run: dict[int, list[tuple]] = {}
    for activity_id, t_s, hr, speed in data["samples"]:
        samples_by_run.setdefault(activity_id, []).append((t_s, hr, speed))
    outdoor = {
        run["id"]: run for run in data["runs"]
        if not run["indoor"] and run["moving"] >= cfg["hr_drift_min_duration_s"]
    }
    drift_expected: dict[int, dict] = {}
    for activity_id, samples in samples_by_run.items():
        if activity_id not in outdoor:
            continue
        times = [t_s for t_s, _hr, _speed in samples]
        middle = (min(times) + max(times)) / 2
        usable = [
            (t_s, hr, speed) for t_s, hr, speed in samples
            if hr is not None and speed is not None and speed > 0
        ]
        first = [(hr, speed) for t_s, hr, speed in usable if t_s <= middle]
        second = [(hr, speed) for t_s, hr, speed in usable if t_s > middle]
        if len(first) < 2 or len(second) < 2:
            continue
        first_ratio = st.mean(speed for _hr, speed in first) / st.mean(hr for hr, _s in first)
        second_ratio = st.mean(speed for _hr, speed in second) / st.mean(hr for hr, _s in second)
        drift_expected[activity_id] = {
            "first_samples": len(first),
            "second_samples": len(second),
            "first_ratio": first_ratio,
            "second_ratio": second_ratio,
            "drift_pct": (first_ratio - second_ratio) / first_ratio * 100,
        }

    # -- readiness_daily ---------------------------------------------------
    readiness_expected: dict[date, dict] = {}
    for night in nights:
        day = night["date"]
        sleep_ratio = sleep_expected[day]["total_ratio"]
        hrv_row = hrv_index.get(day)
        band = hrv_expected[day]["band"] if hrv_row else None
        previous_day = day - timedelta(days=1)
        load_row = load_expected.get(previous_day)
        acwr = load_row["acwr"] if load_row else None
        chronic_prev = load_row["chronic_load"] if load_row else None

        if sleep_ratio is None:
            sleep_light = "unknown"
        elif sleep_ratio < cfg["readiness_sleep_red_ratio"]:
            sleep_light = "red"
        elif sleep_ratio < cfg["readiness_sleep_ok_ratio"]:
            sleep_light = "yellow"
        else:
            sleep_light = "green"

        hrv_light = band or "unknown"

        if acwr is None:
            load_light = "unknown"
        elif chronic_prev < cfg["readiness_acwr_min_chronic"]:
            load_light = "unknown"
        elif acwr > cfg["readiness_acwr_red"]:
            load_light = "red"
        elif acwr > cfg["readiness_acwr_yellow"]:
            load_light = "yellow"
        else:
            load_light = "green"

        lights = (sleep_light, hrv_light, load_light)
        for level in ("red", "yellow", "green"):
            if level in lights:
                light = level
                break
        else:
            light = "unknown"

        reasons: list[str] = []
        if sleep_light == "unknown":
            reasons.append("sleep no baseline yet")
        elif sleep_light != "green":
            reasons.append(f"sleep {sql_round(sleep_ratio * 100)}% of usual")
        if hrv_light == "red":
            reasons.append("HRV well below normal range")
        elif hrv_light == "yellow":
            reasons.append("HRV below normal range")
        elif hrv_light == "unknown":
            reasons.append("HRV no baseline yet" if hrv_row else "HRV no data")
        if load_light == "unknown" and acwr is not None:
            reasons.append("load too little recent training to compare")
        elif load_light != "green" and acwr is not None:
            reasons.append(f"load ratio {sql_round(acwr, 2)}")
        elif load_light == "unknown":
            reasons.append("load no baseline yet" if load_row else "load no data")

        readiness_expected[day] = {
            "sleep_ratio": sleep_ratio,
            "sleep_light": sleep_light,
            "hrv_last_night_ms": hrv_row["last_night_avg_ms"] if hrv_row else None,
            "hrv_light": hrv_light,
            "acwr_previous_day": acwr,
            "load_light": load_light,
            "light": light,
            "reasons": reasons,
            "chronic_load_previous_day": chronic_prev,
        }

    return {
        "sleep_vs_baseline": sleep_expected,
        "sleep_consistency": consistency_expected,
        "hrv_vs_baseline": hrv_expected,
        "daily_load": daily_expected,
        "training_load": load_expected,
        "weekly_volume": weekly_expected,
        "aerobic_efficiency": aerobic_expected,
        "run_hr_drift": drift_expected,
        "readiness_daily": readiness_expected,
    }


# --------------------------------------------------------------------------
# loading and comparing
# --------------------------------------------------------------------------


def load(conn, data: dict) -> None:
    """Insert the fixture the way ``normalize`` would, and refresh the views."""
    with conn.cursor() as cur:
        cur.executemany(
            "insert into sleep_daily (date, bedtime, wake_time, total_s, deep_s, rem_s, source_file)"
            " values (%s, %s, %s, %s, %s, %s, 'oracle')"
            " on conflict (date) do nothing",
            [(row["date"], row["bedtime"], row["wake_time"], row["total_s"],
              row["deep_s"], row["rem_s"]) for row in data["sleep"]],
        )
        cur.executemany(
            "insert into hrv_daily (date, last_night_avg_ms, source_file)"
            " values (%s, %s, 'oracle') on conflict (date) do nothing",
            [(row["date"], row["last_night_avg_ms"]) for row in data["hrv"]],
        )
        cur.executemany(
            "insert into activities (activity_id, type_key, start_time, start_time_local,"
            " duration_s, activity_training_load, source_file)"
            " values (%s, %s, %s, %s, %s, %s, 'oracle')",
            [(row["id"], row["type"], row["start"], row["local"].replace(tzinfo=None),
              row["duration"], row["load"]) for row in data["activities"]],
        )
        cur.executemany(
            "insert into runs (activity_id, type_key, indoor, start_time, start_time_local,"
            " duration_s, moving_duration_s, distance_m, avg_hr_bpm, max_hr_bpm,"
            " avg_speed_m_per_s, source_file)"
            " values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'oracle')",
            [(row["id"], row["type"], row["indoor"], row["start"],
              row["local"].replace(tzinfo=None), row["duration"], row["moving"],
              row["distance"], row["hr"], row["hr"], row["speed"]) for row in data["runs"]],
        )
        with cur.copy(
            "copy run_samples (activity_id, t_s, hr_bpm, speed_m_per_s, source_file)"
            " from stdin"
        ) as copy:
            for activity_id, t_s, hr, speed in data["samples"]:
                copy.write_row((activity_id, t_s, hr, speed, "oracle"))
    conn.commit()


def _reason_matches(got: str, want: str) -> bool:
    """Reasons differ only if a number lands on a rounding boundary.

    ``'sleep 87% of usual'`` is built from PostgreSQL's exact ``numeric`` while the
    oracle works in float, so allow one rounding unit and nothing else.
    """
    if got == want:
        return True
    got_head, _, got_tail = got.partition(" ")
    want_head, _, want_tail = want.partition(" ")
    if got_head != want_head:
        return False
    try:
        got_number = float("".join(ch for ch in got_tail if ch.isdigit() or ch == "."))
        want_number = float("".join(ch for ch in want_tail if ch.isdigit() or ch == "."))
    except ValueError:
        return False
    tolerance = 1.0 if "% of usual" in want_tail else 0.011
    return abs(got_number - want_number) <= tolerance


class OracleTests(LiveDatabaseCase):
    """The real views against :func:`recompute`, row by row."""

    #: Loaded once per class: ~200k sample rows are worth keeping for nine tests.
    truncate = False

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.data = generate()
        conn = connect(cls.settings, cls.name)
        try:
            load(conn, cls.data)
            config = {
                row[0]: float(row[1])
                for row in conn.execute("select key, value from analysis_config").fetchall()
            }
            today = conn.execute(
                "select (now() at time zone 'America/Los_Angeles')::date"
            ).fetchone()[0]
        finally:
            conn.close()
        cls.expected = recompute(cls.data, config=config, today=today)
        db.refresh_views(replace(cls.settings, dbname=cls.name), force=True)

    def compare(self, view: str, key: str, rows: list[dict], expected: dict,
                *, tolerance: float = 1e-6, reasons: bool = False) -> None:
        """Compare one view's rows against the oracle's map, row by row."""
        self.assertEqual(len(rows), len(expected), f"{view}: row count")
        seen = set()
        for row in rows:
            identity = row.pop(key)
            self.assertIn(identity, expected, f"{view}: unexpected row {identity}")
            seen.add(identity)
            want = expected[identity]
            for column, wanted in want.items():
                got = row[column]
                where = f"{view}[{identity}].{column}"
                if reasons and column == "reasons":
                    self.assertEqual(len(got), len(wanted), f"{where}: {got} != {wanted}")
                    for left, right in zip(got, wanted):
                        self.assertTrue(
                            _reason_matches(left, right), f"{where}: {got} != {wanted}"
                        )
                elif wanted is None:
                    self.assertIsNone(got, where)
                elif got is None:
                    self.fail(f"{where}: NULL, expected {wanted!r}")
                elif isinstance(wanted, str):
                    self.assertEqual(got, wanted, where)
                elif isinstance(wanted, int) and not isinstance(wanted, bool):
                    self.assertEqual(got, wanted, where)
                else:
                    self.assertAlmostEqual(
                        got, wanted, delta=tolerance * max(1.0, abs(wanted)), msg=where
                    )
        self.assertEqual(seen, set(expected), f"{view}: missing rows")

    def test_data_is_what_the_generator_says(self):
        # A guard on the fixture itself: if the load silently dropped rows, the
        # comparisons below would be comparing a view against its own absence.
        self.assertEqual(
            self.scalar("select count(*) from sleep_daily"), len(_sleep_rows(self.data))
        )
        self.assertEqual(self.scalar("select count(*) from activities"), len(self.data["activities"]))
        self.assertEqual(self.scalar("select count(*) from run_samples"), len(self.data["samples"]))
        self.assertGreater(len(self.data["samples"]), 50_000, "too little data to be a test")

    def test_sleep_vs_baseline(self):
        self.compare(
            "sleep_vs_baseline", "date",
            self.rows("select * from sleep_vs_baseline"),
            self.expected["sleep_vs_baseline"],
        )

    def test_sleep_consistency(self):
        self.compare(
            "sleep_consistency", "date",
            self.rows("select * from sleep_consistency"),
            self.expected["sleep_consistency"],
        )

    def test_hrv_vs_baseline(self):
        # Only the columns the oracle computes; Garmin's own are a passthrough.
        rows = self.rows(
            "select date, last_night_avg_ms, week_mean_ms, week_nights, base_mean_ms,"
            " base_sd_ms, nights_in_baseline, band from hrv_vs_baseline"
        )
        self.compare("hrv_vs_baseline", "date", rows, self.expected["hrv_vs_baseline"])

    def test_daily_load(self):
        self.compare(
            "daily_load", "date",
            self.rows("select * from daily_load"),
            self.expected["daily_load"],
        )

    def test_training_load(self):
        self.compare(
            "training_load", "date",
            self.rows("select * from training_load"),
            self.expected["training_load"],
        )

    def test_weekly_volume(self):
        self.compare(
            "weekly_volume", "week_start",
            self.rows("select * from weekly_volume"),
            self.expected["weekly_volume"],
            tolerance=1e-9,
        )

    def test_aerobic_efficiency(self):
        self.compare(
            "aerobic_efficiency", "activity_id",
            self.rows("select * from aerobic_efficiency"),
            self.expected["aerobic_efficiency"],
        )

    def test_run_hr_drift(self):
        rows = self.rows(
            "select activity_id, first_samples, second_samples, first_ratio, second_ratio,"
            " drift_pct from run_hr_drift"
        )
        self.compare("run_hr_drift", "activity_id", rows, self.expected["run_hr_drift"],
                     tolerance=1e-6)

    def test_readiness_daily(self):
        self.compare(
            "readiness_daily", "date",
            self.rows("select * from readiness_daily"),
            self.expected["readiness_daily"],
            reasons=True,
        )

    def test_readiness_daily_with_the_load_guard_engaged(self):
        # The fixture trains steadily (chronic never below ~39), so the stock
        # readiness_acwr_min_chronic=15 never fires. Raise it into the fixture's range
        # so a good share of days are guarded, and check every row again.
        threshold = 60.0
        self.set_config(readiness_acwr_min_chronic=threshold)
        self.addCleanup(self.set_config, readiness_acwr_min_chronic=15)
        config = {
            row[0]: float(row[1])
            for row in self.conn.execute("select key, value from analysis_config").fetchall()
        }
        today = self.conn.execute(
            "select (now() at time zone 'America/Los_Angeles')::date"
        ).fetchone()[0]
        expected = recompute(self.data, config=config, today=today)["readiness_daily"]
        guarded = [v for v in expected.values()
                   if v["acwr_previous_day"] is not None
                   and v["chronic_load_previous_day"] < threshold]
        self.assertGreater(len(guarded), 50, "the guard barely fires; pick a higher threshold")
        self.assertLess(len(guarded), len(expected) - 50, "the guard fires everywhere")
        self.compare("readiness_daily", "date",
                     self.rows("select * from readiness_daily"), expected, reasons=True)

    def test_the_fixture_actually_exercises_the_hard_cases(self):
        # A fixture that never crosses midnight would pass without testing anything.
        self.assertEqual(
            self.scalar(
                "select count(*) from sleep_daily"
                " where (bedtime at time zone 'America/Los_Angeles')::time < time '12:00'"
            ) > 0,
            True,
            "no bedtime after midnight in the fixture",
        )
        self.assertEqual(
            self.scalar(
                "select count(*) from activities"
                " where (start_time at time zone 'America/Los_Angeles')::date"
                "     <> (start_time at time zone 'UTC')::date"
            ) > 0,
            True,
            "no activity crossing UTC midnight in the fixture",
        )
        self.assertGreater(
            self.scalar("select count(*) from run_samples where hr_bpm is null"), 0
        )
        self.assertGreater(
            self.scalar("select count(*) from run_samples where speed_m_per_s = 0"), 0
        )
        self.assertGreater(
            self.scalar("select count(*) from activities where activity_training_load is null"), 0
        )
        self.assertGreater(
            self.scalar("select count(*) from sleep_daily where deep_s is null"), 0
        )
        self.assertGreater(self.scalar("select count(*) from runs where indoor"), 0)


if __name__ == "__main__":
    unittest.main()
