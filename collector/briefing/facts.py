"""One function per morning: gather the facts for a date, from the views only.

Every number here comes from a Phase 4 view; every threshold from ``analysis_config``
(through ``analysis_cfg``) or from the ``hrv_vs_baseline`` row itself. Nothing is
recomputed, and nothing is guessed: an input that is missing becomes a sentence, not
a zero and not a ``None``.

Formatting lives here, next to the values, so the template has one source of strings
and the number check has one source of the numbers it may allow.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

__all__ = [
    "FACTS_SQL",
    "Facts",
    "RUN_SQL",
    "RunFacts",
    "fmt_hours",
    "fmt_minutes",
    "fmt_pace",
    "fmt_pct",
    "fmt_threshold",
    "fmt_two_places",
    "gather",
]

#: Today's readiness and the inputs behind it, plus yesterday's load.
#: ``analysis_cfg`` is the Phase 4 helper that reads ``analysis_config``, so the
#: ACWR lines and the HRV band edges are the same numbers the views used.
FACTS_SQL = """
with day as (select %(day)s::date as d)
select day.d                                             as date,
       r.light,
       r.reasons,
       r.load_light,
       r.acwr_previous_day,
       r.chronic_load_previous_day,
       s.total_s,
       s.total_ratio,
       s.deep_rem_ratio,
       s.bed_offset_delta_min,
       s.nights_in_baseline,
       h.last_night_avg_ms,
       h.base_mean_ms,
       h.base_sd_ms,
       h.band,
       h.base_mean_ms - analysis_cfg('readiness_hrv_yellow_sd') * h.base_sd_ms as hrv_low_ms,
       h.base_mean_ms + analysis_cfg('readiness_hrv_yellow_sd') * h.base_sd_ms as hrv_high_ms,
       t.acute_load,
       t.chronic_load,
       t.acwr,
       t.days_in_window,
       analysis_cfg('readiness_acwr_yellow')      as acwr_yellow,
       analysis_cfg('readiness_acwr_red')         as acwr_red,
       analysis_cfg('readiness_acwr_min_chronic') as acwr_min_chronic,
       st.strained,
       st.resting_hr_up_bpm,
       st.respiration_up_per_min,
       (now() at time zone analysis_tz())::date  as local_today
from day
left join readiness_daily r on r.date = day.d
left join sleep_vs_baseline s on s.date = day.d
left join hrv_vs_baseline   h on h.date = day.d
left join training_load     t on t.date = day.d - 1
left join strain_daily      st on st.date = day.d
"""

#: Yesterday's main run: the longest one, earliest start as the tie-break.
RUN_SQL = """
select r.activity_id,
       r.local_date,
       r.distance_km,
       r.avg_pace_s_per_km,
       r.avg_hr_bpm,
       r.indoor,
       r.drift_pct,
       coalesce(r.avg_hr_bpm <= analysis_cfg('easy_run_max_avg_hr'), false) as easy,
       -- Phase 8: was it hot? Both numbers are already time-weighted over the run.
       w.temperature_c,
       w.dew_point_c,
       coalesce(analysis_cfg('briefing_warm_temperature_c'), 24) as warm_temperature_c,
       coalesce(analysis_cfg('briefing_warm_dew_point_c'), 18)     as warm_dew_point_c
from runs_overview r
left join per_run_weather w using (activity_id)
where r.local_date = %(day)s::date - 1
order by r.moving_duration_s desc nulls last, r.start_time_local
limit 1
"""


def _decimal(value: Any) -> Decimal:
    return value if isinstance(value, Decimal) else Decimal(str(value))


def fmt_hours(total_s: Any) -> str | None:
    """``27000 -> "7.5 h"``, ``25200 -> "7 h"``."""
    if total_s is None:
        return None
    hours = (_decimal(total_s) / 3600).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)
    return f"{format(hours.normalize(), 'f')} h"


def fmt_pct(ratio: Any) -> str | None:
    """``1.06 -> "106%"`` (a ratio, not a percentage)."""
    if ratio is None:
        return None
    percent = (_decimal(ratio) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    return f"{percent}%"


def fmt_pace(seconds: Any) -> str | None:
    """``402 -> "6:42"``, and ``359.6 -> "6:00"``.

    The rounding happens **before** the split: rounding the minutes and the seconds
    separately turns 359.6 into "5:60", which is not a time anyone reads.
    """
    if seconds is None:
        return None
    total = int(_decimal(seconds).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    if total < 0:
        return None
    return f"{total // 60}:{total % 60:02d}"


def fmt_threshold(value: Any) -> str:
    """``1.30 -> "1.3"``, ``1.5 -> "1.5"``: how a threshold is written in a sentence."""
    if value is None:
        return "?"
    return format(_decimal(value).normalize(), "f")


def fmt_two_places(value: Any) -> str:
    """``1.4285 -> "1.43"``, ``1.4 -> "1.4"``: an ACWR as a sentence spells it."""
    if value is None:
        return "?"
    quantized = _decimal(value).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return format(quantized.normalize(), "f")


#: A bedtime worth a sentence. Below this the offset is noise, and the line is
#: precious (four lines, ~70 characters each).
BEDTIME_NOTABLE_MIN = 45


def _bedtime(offset: Any) -> str | None:
    """The bedtime phrase, or ``None`` when the offset is too small to mention."""
    if offset is None:
        return None
    minutes = int(_decimal(offset).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    if abs(minutes) < BEDTIME_NOTABLE_MIN:
        return None
    return fmt_minutes(minutes)


def fmt_minutes(offset: Any) -> str | None:
    """``12 -> "12 min later"``, ``-12 -> "12 min earlier"``."""
    if offset is None:
        return None
    minutes = int(_decimal(offset).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    if minutes == 0:
        return "on time"
    return f"{abs(minutes)} min {'later' if minutes > 0 else 'earlier'}"


def _float_or_none(value: Any) -> float | None:
    try:
        return None if value is None else float(value)
    except (TypeError, ValueError):  # pragma: no cover - the view returns numerics
        return None


def warm_clause(run_row: Mapping[str, Any] | None) -> str | None:
    """``warm: 24 °C`` when the run was hot, ``None`` when it was not (or unknown).

    Temperature leads and dew point follows only when it clears its own threshold --
    the dew point is the number the analysis uses, but "24 °C" is the one a person
    recognises. A run with no weather yet says nothing rather than guessing.
    """
    if not run_row:
        return None
    temperature = _float_or_none(run_row.get("temperature_c"))
    dew_point = _float_or_none(run_row.get("dew_point_c"))
    if temperature is None:
        return None
    warm_at = _float_or_none(run_row.get("warm_temperature_c"))
    dew_at = _float_or_none(run_row.get("warm_dew_point_c"))
    if warm_at is None or temperature < warm_at:
        return None
    clause = f"warm: {int(round(temperature))} °C"
    if dew_point is not None and dew_at is not None and dew_point >= dew_at:
        clause += f", dew {int(round(dew_point))} °C"
    return clause


@dataclass(frozen=True)
class RunFacts:
    """Yesterday's run, already formatted for a sentence."""

    activity_id: Any
    distance_km: float
    pace_s_per_km: float | None
    avg_hr_bpm: float | None
    indoor: bool
    drift_pct: float | None
    easy: bool
    #: Phase 8. ``warm`` is the whole clause ("warm: 24 °C"), or ``None`` when the run
    #: was cool, has no weather yet, or the clause did not fit the line.
    warm: str | None = None
    warm_temperature_c: float | None = None
    warm_dew_point_c: float | None = None


@dataclass(frozen=True)
class Facts:
    """Everything the template needs, already rounded, already worded."""

    date: date
    light: str                    # green | yellow | red | unknown
    reasons: tuple[str, ...]
    sleep_missing: bool
    sleep_hours: str | None
    sleep_pct: str | None
    deep_rem: str | None
    bedtime: str | None
    hrv_missing: bool
    hrv_ms: str | None
    hrv_range: str | None
    hrv_band: str | None          # green | yellow | red | None (no baseline yet)
    load_state: str               # rated | guarded | missing
    acwr: float | None
    acwr_yellow: str
    acwr_red: str
    run: RunFacts | None
    #: Strain signs (011): None on a normal day, else the two printed deltas.
    strain_rhr_up: str | None = None     # "+9"
    strain_resp_up: str | None = None    # "+3" / "+1.5"

    @classmethod
    def from_rows(cls, row: dict, run_row: dict | None = None) -> "Facts":
        """Build the facts from one facts row and (optionally) one run row."""
        day = row["date"]
        load_light = row.get("load_light")
        acwr = row.get("acwr")
        if load_light == "unknown" and acwr is not None:
            load_state = "guarded"
        elif load_light == "unknown" or acwr is None:
            load_state = "missing"
        else:
            load_state = "rated"

        low, high = row.get("hrv_low_ms"), row.get("hrv_high_ms")
        hrv_range = None
        if low is not None and high is not None:
            hrv_range = f"{int(Decimal(str(low)).quantize(Decimal('1'), rounding=ROUND_HALF_UP))}–{int(Decimal(str(high)).quantize(Decimal('1'), rounding=ROUND_HALF_UP))}"

        deep_rem = None
        if row.get("deep_rem_ratio") is not None:
            deep_rem = f"deep+REM {fmt_pct(row['deep_rem_ratio'])}"

        run = None
        if run_row is not None:
            run = RunFacts(
                activity_id=run_row.get("activity_id"),
                distance_km=float(run_row["distance_km"]),
                pace_s_per_km=(
                    float(run_row["avg_pace_s_per_km"])
                    if run_row.get("avg_pace_s_per_km") is not None
                    else None
                ),
                avg_hr_bpm=(
                    float(run_row["avg_hr_bpm"])
                    if run_row.get("avg_hr_bpm") is not None
                    else None
                ),
                indoor=bool(run_row.get("indoor")),
                drift_pct=(
                    float(run_row["drift_pct"])
                    if run_row.get("drift_pct") is not None
                    else None
                ),
                easy=bool(run_row.get("easy")),
                warm=warm_clause(run_row),
                warm_temperature_c=_float_or_none(run_row.get("temperature_c")),
                warm_dew_point_c=_float_or_none(run_row.get("dew_point_c")),
            )

        return cls(
            date=day,
            light=row.get("light") or "unknown",
            reasons=tuple(row.get("reasons") or ()),
            sleep_missing=row.get("total_s") is None,
            sleep_hours=fmt_hours(row.get("total_s")),
            sleep_pct=fmt_pct(row.get("total_ratio")),
            deep_rem=deep_rem,
            bedtime=_bedtime(row.get("bed_offset_delta_min")),
            hrv_missing=row.get("last_night_avg_ms") is None,
            hrv_ms=(
                f"{int(row['last_night_avg_ms'])} ms"
                if row.get("last_night_avg_ms") is not None
                else None
            ),
            hrv_range=hrv_range,
            hrv_band=row.get("band"),
            load_state=load_state,
            acwr=(float(acwr) if acwr is not None else None),
            acwr_yellow=fmt_threshold(row.get("acwr_yellow")),
            acwr_red=fmt_threshold(row.get("acwr_red")),
            run=run,
            strain_rhr_up=(_signed(row.get("resting_hr_up_bpm"), places=0)
                           if row.get("strained") else None),
            strain_resp_up=(_signed(row.get("respiration_up_per_min"), places=1)
                            if row.get("strained") else None),
        )

    def as_dict(self) -> dict:
        """A flat view for ``--dry-run`` and for the log line at DEBUG."""
        return {
            "date": self.date.isoformat(),
            "light": self.light,
            "reasons": list(self.reasons),
            "sleep_missing": self.sleep_missing,
            "sleep_hours": self.sleep_hours,
            "sleep_pct": self.sleep_pct,
            "deep_rem": self.deep_rem,
            "bedtime": self.bedtime,
            "hrv_missing": self.hrv_missing,
            "hrv_ms": self.hrv_ms,
            "hrv_range": self.hrv_range,
            "hrv_band": self.hrv_band,
            "load_state": self.load_state,
            "acwr": self.acwr,
            "acwr_yellow": self.acwr_yellow,
            "acwr_red": self.acwr_red,
            "strain_rhr_up": self.strain_rhr_up,
            "strain_resp_up": self.strain_resp_up,
            "run": None if self.run is None else {
                "activity_id": self.run.activity_id,
                "distance_km": self.run.distance_km,
                "pace_s_per_km": self.run.pace_s_per_km,
                "avg_hr_bpm": self.run.avg_hr_bpm,
                "indoor": self.run.indoor,
                "drift_pct": self.run.drift_pct,
                "easy": self.run.easy,
            },
        }


def _signed(value: Any, *, places: int) -> str | None:
    """'+9', '+3', '+1.5': rounded half up, trailing '.0' dropped, always signed."""
    if value is None:
        return None
    quantum = Decimal(1) if places == 0 else Decimal(1).scaleb(-places)
    rounded = _decimal(value).quantize(quantum, rounding=ROUND_HALF_UP)
    text = format(rounded.normalize(), "f") if rounded != rounded.to_integral() else str(int(rounded))
    return f"+{text}" if rounded > 0 else text


def _rows(cursor: Any, sql: str, params: dict) -> list[dict]:
    cursor.execute(sql, params)
    names = [column.name for column in cursor.description]
    return [dict(zip(names, row)) for row in cursor.fetchall()]


def gather(conn: Any, day: date) -> Facts:
    """Read the facts for ``day`` out of the views. One facts row, one run row."""
    with conn.cursor() as cur:
        rows = _rows(cur, FACTS_SQL, {"day": day})
        if not rows:  # pragma: no cover - the CTE always yields one row
            raise LookupError(f"no facts row for {day}")
        run_rows = _rows(cur, RUN_SQL, {"day": day})
    return Facts.from_rows(rows[0], run_rows[0] if run_rows else None)
