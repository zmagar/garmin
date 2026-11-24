"""FIT parsing, exercised on a FIT file this test builds itself.

The file is written byte by byte from **invented** values (a 13-second, 1 Hz
"activity"), so nothing real is stored in ``tests/``. The checks need
``fitdecode``; without it they skip, and ``python3 -m unittest`` still runs the
rest of the suite with only the standard library.

Run them for real inside the image, where the dependency exists::

    docker compose run --rm -v "$PWD/tests:/app/tests:ro" \\
        --entrypoint python collector -m unittest
"""

from __future__ import annotations

import importlib.util
import struct
import unittest
from datetime import datetime, timezone

from collector import parse

HAVE_FITDECODE = importlib.util.find_spec("fitdecode") is not None

UINT8, UINT16, UINT32 = 0x02, 0x84, 0x86

#: FIT epoch, duplicated here so the test does not lean on the code it tests.
FIT_EPOCH = datetime(1989, 12, 31, tzinfo=timezone.utc)

#: An invented activity start. Real-sized on purpose: fitdecode only turns
#: timestamps >= 0x10000000 into datetimes, which is what real watch files hold.
START = datetime(2026, 11, 9, 0, 37, 30, tzinfo=timezone.utc)
START_SECONDS = int((START - FIT_EPOCH).total_seconds())  # a real-sized timestamp

#: The FIT "invalid" sentinel for a uint16 field.
INVALID_UINT16 = 0xFFFF


def _crc(data: bytes) -> int:
    """The FIT CRC-16 (poly 0xA001), as used by the file and header trailers."""
    crc = 0
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return crc & 0xFFFF


class FitBuilder:
    """Minimal FIT writer: definition and data messages, with a real header."""

    def __init__(self) -> None:
        self._body = bytearray()
        self._definitions: dict[int, list[tuple[int, int, int]]] = {}

    def define(self, local: int, global_num: int, fields: list[tuple[int, int, int]]) -> None:
        self._definitions[local] = fields
        header = bytes([0x40 | local, 0, 0])  # definition header, reserved, architecture=0 (little endian)
        body = struct.pack("<H", global_num) + bytes([len(fields)])
        for number, size, base_type in fields:
            body += bytes([number, size, base_type])
        self._body += header + body

    def add(self, local: int, *values: int) -> None:
        fields = self._definitions[local]
        payload = b"".join(
            int(value).to_bytes(size, "little") for (number, size, base), value in zip(fields, values)
        )
        self._body += bytes([local]) + payload

    def build(self) -> bytes:
        body = bytes(self._body)
        tail = struct.pack("<BBHI4s", 14, 0x10, 21192, len(body), b".FIT")
        header = tail + struct.pack("<H", _crc(tail))
        whole = header + body
        return whole + struct.pack("<H", _crc(whole))


def synthetic_fit(*, with_session: bool = True, records: int = 13) -> bytes:
    """A tiny activity: one lap, ``records`` records at 1 Hz, invented numbers."""
    fit = FitBuilder()

    fit.define(0, 0, [(0, 1, UINT8), (1, 2, UINT16), (2, 2, UINT16), (3, 4, UINT32), (4, 4, UINT32)])
    fit.add(0, 4, 1, 1, 1234, START_SECONDS)  # file_id: activity, Garmin, serial, created

    if with_session:
        fit.define(
            1,
            18,
            [(253, 4, UINT32), (2, 4, UINT32), (7, 4, UINT32), (8, 4, UINT32), (9, 4, UINT32)],
        )
        # timestamp, start_time, total_elapsed_time (ms), total_timer_time (ms),
        # total_distance (cm)  ->  60 s, 1000 m
        fit.add(1, START_SECONDS, START_SECONDS, 60000, 60000, 100000)

    fit.define(
        2,
        19,
        [
            (253, 4, UINT32),
            (2, 4, UINT32),
            (7, 4, UINT32),
            (8, 4, UINT32),
            (9, 4, UINT32),
            (13, 2, UINT16),
            (14, 2, UINT16),
            (15, 1, UINT8),
            (16, 1, UINT8),
            (17, 1, UINT8),
            (18, 1, UINT8),
            (19, 2, UINT16),
            (20, 2, UINT16),
            (21, 2, UINT16),
            (22, 2, UINT16),
            (25, 1, 0x00),  # sport (enum): 1 = running -> *_running_cadence sub-fields
        ],
    )
    fit.add(
        2,
        START_SECONDS,  # timestamp
        START_SECONDS,  # start_time
        60000,  # total_elapsed_time -> 60 s
        60000,  # total_timer_time   -> 60 s
        100000,  # total_distance     -> 1000 m
        2000,  # avg_speed          -> 2.0 m/s
        2500,  # max_speed          -> 2.5 m/s
        120,  # avg_heart_rate
        150,  # max_heart_rate
        80,  # avg_cadence, per leg -> 160 spm
        88,  # max_cadence, per leg -> 176 spm
        300,  # avg_power
        350,  # max_power
        INVALID_UINT16,  # total_ascent, "invalid" -> NULL
        INVALID_UINT16,  # total_descent, "invalid" -> NULL
        1,  # sport: running
    )

    fit.define(
        3,
        20,
        [
            (253, 4, UINT32),
            (3, 1, UINT8),
            (4, 1, UINT8),
            (5, 4, UINT32),
            (7, 2, UINT16),
            (73, 4, UINT32),
            (53, 1, UINT8),
        ],
    )
    for second in range(records):
        fit.add(
            3,
            START_SECONDS + second,  # timestamp
            100 + second,  # heart_rate
            80,  # cadence (per leg)
            second * 250,  # distance (cm) -> 2.5 m/s
            200 + second,  # power
            2500,  # enhanced_speed -> 2.5 m/s
            64 if second == 10 else 0,  # fractional_cadence: raw 64 / 128 = half a step
        )
    return fit.build()


@unittest.skipUnless(HAVE_FITDECODE, "fitdecode is not installed here")
class FitParsingTests(unittest.TestCase):
    def parse(self, **kwargs: object):
        return parse.parse_fit(synthetic_fit(**kwargs), 42000000001, "fit/42000000001.fit")

    def test_the_frames_are_readable(self):
        names = [name for name, _fields in parse.fit_frames(synthetic_fit())]
        self.assertEqual(names[0], "file_id")
        self.assertIn("session", names)
        self.assertIn("lap", names)
        self.assertEqual(names.count("record"), 13)

    def test_a_lap_maps_field_by_field(self):
        laps, _samples = self.parse()
        self.assertEqual(len(laps), 1)
        lap = laps[0]
        self.assertEqual(lap["activity_id"], 42000000001)
        self.assertEqual(lap["lap_no"], 1)
        self.assertEqual(lap["start_time"], START)
        self.assertAlmostEqual(lap["elapsed_s"], 60.0)
        self.assertAlmostEqual(lap["duration_s"], 60.0)
        self.assertAlmostEqual(lap["distance_m"], 1000.0)
        self.assertEqual(lap["avg_hr_bpm"], 120)
        self.assertEqual(lap["max_hr_bpm"], 150)
        self.assertAlmostEqual(lap["avg_speed_m_per_s"], 2.0)
        self.assertAlmostEqual(lap["max_speed_m_per_s"], 2.5)
        self.assertAlmostEqual(lap["avg_pace_s_per_km"], 500.0)
        self.assertEqual(lap["avg_cadence_spm"], 160)  # per-leg 80 -> steps/min
        self.assertEqual(lap["max_cadence_spm"], 176)
        self.assertAlmostEqual(lap["avg_power_w"], 300.0)
        self.assertAlmostEqual(lap["max_power_w"], 350.0)
        self.assertIsNone(lap["total_ascent_m"])  # FIT "invalid" is NULL, not 65535
        self.assertIsNone(lap["total_descent_m"])
        self.assertEqual(lap["source_file"], "fit/42000000001.fit")

    def test_samples_are_one_row_per_five_seconds(self):
        _laps, samples = self.parse()
        self.assertEqual([row["t_s"] for row in samples], [0, 5, 10])
        self.assertEqual([row["hr_bpm"] for row in samples], [100, 105, 110])
        self.assertEqual([row["power_w"] for row in samples], [200, 205, 210])
        self.assertEqual(samples[0]["distance_m"], 0.0)
        self.assertEqual(samples[1]["distance_m"], 12.5)
        for row in samples:
            self.assertAlmostEqual(row["speed_m_per_s"], 2.5)
            self.assertIsNone(row["altitude_m"])  # this FIT records no altitude
            self.assertEqual(row["activity_id"], 42000000001)
            self.assertEqual(row["source_file"], "fit/42000000001.fit")

    def test_cadence_is_steps_per_minute(self):
        _laps, samples = self.parse()
        self.assertEqual(samples[0]["cadence_spm"], 160)  # fractional_cadence 0
        # The record at 10 s carries fractional_cadence raw 64; its FIT scale is
        # 128, so it is 0.5 rpm per leg and the row is 2 * (80 + 0.5) = 161 spm.
        self.assertEqual(samples[2]["cadence_spm"], 161)

    def test_without_a_session_the_first_record_starts_the_clock(self):
        _laps, samples = self.parse(with_session=False)
        self.assertEqual([row["t_s"] for row in samples], [0, 5, 10])

    def test_a_record_without_a_timestamp_is_skipped(self):
        fit = FitBuilder()
        fit.define(0, 20, [(3, 1, UINT8)])
        fit.add(0, 120)
        laps, samples = parse.parse_fit(fit.build(), 42000000002, "fit/42000000002.fit")
        self.assertEqual(laps, [])
        self.assertEqual(samples, [])

    def test_an_activity_with_no_laps_and_no_records_yields_nothing(self):
        fit = FitBuilder()
        fit.define(0, 0, [(0, 1, UINT8)])
        fit.add(0, 4)
        laps, samples = parse.parse_fit(fit.build(), 42000000003, "fit/42000000003.fit")
        self.assertEqual((laps, samples), ([], []))


class FitAvailabilityTests(unittest.TestCase):
    def test_a_missing_fitdecode_is_reported_as_a_parse_error(self):
        # Only meaningful where the dependency really is absent; with fitdecode
        # installed the module is importable and this is a no-op.
        if HAVE_FITDECODE:
            self.skipTest("fitdecode is installed here")
        with self.assertRaises(parse.ParseError):
            list(parse.fit_frames(b"\x00"))


if __name__ == "__main__":
    unittest.main()
