"""Offline tests for the normalized, atomically persisted weight snapshot."""
import json
import stat
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

import weight_snapshot as snapshot


def timestamp(day, hour=0, minute=0):
    return int(datetime(2026, 1, day, hour, minute, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp())


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        self.fetched_at = datetime(2026, 2, 1, 8, 30, tzinfo=ZoneInfo("UTC"))

    def build(self, rows):
        return snapshot.build_snapshot(rows, "2026-01-31", fetched_at=self.fetched_at)

    def test_schema_numeric_normalization_and_whitelist(self):
        result = self.build([{
            "time": str(timestamp(30, 7, 8)),
            "weight": "72.50",
            "bmi": "23.0",
            "body_fat_rate": -1,
            "fat_mass": "0",
            "muscle_mass": "not-measured",
            "skeletal_muscle_mass": "29.2",
            "moisture_rate": "55",
            "bone_mass": float("nan"),
            "visceral_fat": "8",
            "basal_metabolism": "1500.0",
            "body_age": None,
            "zone_offset": 28800,
            "user_id": "private-account",
            "unexpected": "discard-me",
        }])
        self.assertEqual(result["schema_version"], 1)
        self.assertEqual(result["end_date"], "2026-01-31")
        self.assertEqual(result["days"], 28)
        self.assertEqual(result["timezone"], "Asia/Shanghai")
        self.assertEqual(result["fetched_at"], "2026-02-01T16:30:00+08:00")
        row = result["daily"][0]
        self.assertEqual(row["date"], "2026-01-30")
        self.assertEqual(row["time"], timestamp(30, 7, 8))
        self.assertEqual(row["weight"], 72.5)
        self.assertEqual(row["bmi"], 23)
        self.assertEqual(row["moisture_rate"], 55)
        self.assertEqual(row["visceral_fat"], 8)
        self.assertNotIn("body_fat_rate", row)
        self.assertNotIn("fat_mass", row)
        self.assertNotIn("muscle_mass", row)
        self.assertNotIn("bone_mass", row)
        self.assertNotIn("body_age", row)
        self.assertNotIn("zone_offset", row)
        self.assertNotIn("user_id", row)
        self.assertNotIn("unexpected", row)

    def test_sorting_and_daily_deduplication_keep_latest(self):
        result = self.build([
            {"time": timestamp(31, 6), "weight": 73},
            {"time": timestamp(30, 8), "weight": 72},
            {"time": timestamp(30, 20), "weight": "71.5"},
            {"time": timestamp(29, 8), "weight": 74},
            {"time": timestamp(30, 20), "weight": "71.8", "bmi": 23},
        ])
        self.assertEqual([row["date"] for row in result["daily"]],
                         ["2026-01-29", "2026-01-30", "2026-01-31"])
        self.assertEqual([row["weight"] for row in result["daily"]], [74, 71.8, 73])
        self.assertEqual(result["daily"][1]["bmi"], 23)

    def test_invalid_and_nonfinite_weights_are_rejected(self):
        result = self.build([
            {"time": timestamp(1), "weight": 0},
            {"time": timestamp(2), "weight": -1},
            {"time": timestamp(3), "weight": "nan"},
            {"time": timestamp(4), "weight": "inf"},
            {"time": timestamp(5), "weight": None},
            {"time": timestamp(6), "weight": True},
            {"time": timestamp(7), "weight": "bad"},
            {"time": "bad", "weight": 70},
            {"time": timestamp(8) + 0.5, "weight": 70},
            {"time": timestamp(9), "weight": "70"},
        ])
        self.assertEqual(len(result["daily"]), 1)
        self.assertEqual(result["daily"][0]["weight"], 70)

    def test_empty_valid_fetch_produces_empty_daily(self):
        result = self.build([])
        self.assertEqual(result["daily"], [])
        self.assertEqual(result["days"], 28)

    def test_atomic_write_permissions_and_replace_failure_preserve_old_file(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "weight_snapshot.json"
            target.write_text("old-snapshot", encoding="utf-8")
            with patch.object(snapshot.os, "replace", side_effect=OSError("private path")):
                with self.assertRaises(OSError):
                    snapshot.write_snapshot_atomic(self.build([]), target)
            self.assertEqual(target.read_text(encoding="utf-8"), "old-snapshot")
            self.assertEqual(list(Path(directory).glob("*.tmp")), [])

            value = self.build([])
            snapshot.write_snapshot_atomic(value, target)
            self.assertEqual(json.loads(target.read_text(encoding="utf-8")), value)
            self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)

    def test_naive_fetched_at_and_invalid_end_date_are_rejected(self):
        with self.assertRaises(ValueError):
            snapshot.build_snapshot([], "2026-01-31", fetched_at=datetime(2026, 1, 31))
        with self.assertRaises(ValueError):
            snapshot.build_snapshot([], "01/31/2026", fetched_at=self.fetched_at)


if __name__ == "__main__":
    unittest.main()
