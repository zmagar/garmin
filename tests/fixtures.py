"""Payload builders for the Phase 2 tests: the *shape* of the captured samples
with **invented values**.

The real samples in ``samples/`` are never copied into ``tests/``: they are
personal health data. Everything here is made up -- dates in 2024, round numbers
-- and exists only to give the parsers something of the right shape to read.
"""

from __future__ import annotations

from datetime import date, datetime, timezone

#: 2024-03-04T05:00:00Z, the "bedtime" of the invented nights.
SLEEP_START_MS = 1709528400000

#: One invented activity id, reused where a single activity is enough.
ACTIVITY_ID = 41000000001


def _seq(day: str) -> int:
    """A small number derived from the day, so month entries differ from each other."""
    return int(day[-2:]) % 10


def _epoch_ms(day: str, hour: int = 12) -> int:
    return int(datetime.fromisoformat(day).replace(tzinfo=timezone.utc).timestamp() * 1000) + (
        hour * 3600 * 1000
    )


def sleep_payload(calendar_date: str = "2024-03-04", **overrides: object) -> dict:
    """A ``dailySleep`` object (single day, flat) with invented values."""
    payload: dict = {
        "calendarDate": calendar_date,
        "sleepStartTimestampGMT": SLEEP_START_MS,
        "sleepEndTimestampGMT": SLEEP_START_MS + 8 * 3600 * 1000,
        "sleepTimeSeconds": 28800,
        "deepSleepSeconds": 5400,
        "lightSleepSeconds": 14400,
        "remSleepSeconds": 9000,
        "awakeSleepSeconds": 600,
        "awakeCount": 3,
        "avgHeartRate": 57.0,
        "avgSleepStress": 21.0,
        "averageRespirationValue": 14.5,
        "averageSpO2Value": 96.0,
        "sleepScores": {
            "overall": {"qualifierKey": "GOOD", "value": 81},
            "deepPercentage": {"qualifierKey": "GOOD", "value": 19},
        },
    }
    payload.update(overrides)
    return payload


def sleep_summaries(*days: str) -> list:
    """A ``dailySleepSummariesByDate`` month array."""
    return [
        sleep_payload(calendar_date=day, sleepTimeSeconds=27000 + _seq(day) * 60)
        for day in days
    ]


def hrv_summaries(*days: str) -> dict:
    """An HRV month response: a wrapper object, not a bare array."""
    return {
        "hrvSummaries": [
            {
                "calendarDate": day,
                "lastNightAvg": 40 + _seq(day),
                "weeklyAvg": 39 + _seq(day),
                "lastNight5MinHigh": 60 + _seq(day),
                "status": "BALANCED",
                "feedbackPhrase": f"HRV_BALANCED_{_seq(day)}",
                "baseline": {
                    "balancedLow": 34,
                    "balancedUpper": 46,
                    "lowUpper": 30,
                    "markerValue": 0.4,
                },
            }
            for day in days
        ],
        "userProfilePk": 1234567,
    }


def daily_summaries(*days: str) -> dict:
    """A ``dailysummaries`` response: a wrapper object with a ``data`` array."""
    return {
        "data": [
            {
                "calendarDate": day,
                "heartRate": {"restingValue": 50 + _seq(day)},
                "bodyBattery": {"maxValue": 70 + _seq(day), "minValue": 10 + _seq(day)},
                "stress": {"avgLevel": 20 + _seq(day)},
            }
            for day in days
        ]
    }


def body_battery(*days: str) -> list:
    """A Body Battery day report: two points per day, as Garmin sends it."""
    return [
        {
            "date": day,
            "charged": 40,
            "drained": 30,
            "bodyBatteryValuesArray": [
                [_epoch_ms(day, 0), 80 + _seq(day)],
                [_epoch_ms(day, 20), 15 + _seq(day)],
            ],
        }
        for day in days
    ]


def stress(*days: str) -> list:
    """A stress month array: ``values`` is an object, not a pair array."""
    return [
        {
            "calendarDate": day,
            "values": {
                "overallStressLevel": 25 + _seq(day),
                "highStressDuration": 600,
                "lowStressDuration": 1200,
                "mediumStressDuration": 300,
                "restStressDuration": 2400,
            },
        }
        for day in days
    ]


def activity_row(**overrides: object) -> dict:
    """One row of an ``activities/search`` response."""
    row: dict = {
        "activityId": ACTIVITY_ID,
        "activityType": {"typeKey": "running", "typeId": 1, "parentTypeId": 17},
        "activityName": "Invented run",
        "startTimeLocal": "2024-03-05 07:30:00",
        "startTimeGMT": "2024-03-05 15:30:00",
        "beginTimestamp": 1709652600000,
        "duration": 1800.5,
        "distance": 5000.0,
        "averageHR": 141.0,
        "elevationGain": 22.5,
        "activityTrainingLoad": 88.5,
    }
    row.update(overrides)
    return row


def run_detail(**overrides: object) -> dict:
    """An ``activity/{id}`` document (summaryDTO + activityTypeDTO)."""
    detail: dict = {
        "activityId": ACTIVITY_ID,
        "activityTypeDTO": {"typeKey": "running", "typeId": 1},
        "metadataDTO": {"lapCount": 2},
        "timeZoneUnitDTO": {"timeZone": "America/Los_Angeles"},
        "summaryDTO": {
            "startTimeGMT": "2024-03-05T15:30:00.0",
            "startTimeLocal": "2024-03-05T07:30:00.0",
            "duration": 1800.5,
            "movingDuration": 1750.0,
            "distance": 5000.0,
            "averageHR": 141.0,
            "maxHR": 168.0,
            "averageSpeed": 2.5,
            "maxSpeed": 3.25,
            "averageRunCadence": 158.5,
            "maxRunCadence": 172.0,
            "strideLength": 95.0,
            "groundContactTime": 320.0,
            "verticalOscillation": 7.4,
            "verticalRatio": 9.1,
            "averagePower": 301.0,
            "trainingEffect": 3.6,
            "trainingEffectLabel": "TEMPO",
            "anaerobicTrainingEffect": 0.4,
            "activityTrainingLoad": 101.5,
        },
    }
    detail.update(overrides)
    return detail


def day(value: str) -> date:
    """``date`` for a ``YYYY-MM-DD`` string, for assertions."""
    return date.fromisoformat(value)
