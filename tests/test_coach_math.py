"""Check numerical answers against independent fixed profiles."""

import json
import tempfile
import unittest
import zlib
from pathlib import Path

from coach_service import engine, manage, metrics, store
from tests.coach_support import START, fit


class Calculations(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "run.fit"
        self.c = store.db(":memory:")
        self.addCleanup(self.c.close)

    def build(self, **kwargs):
        self.path.write_bytes(fit(**kwargs))
        self.meta = store.ingest(self.c, self.path)

    def ask(self, op, **kwargs):
        value = engine.answer(self.c, dict(op=op, **kwargs))
        self.assertNotIn("error", value, value)
        return value.get("result", value)

    def test_track_splits_and_speed_duration_curve(self):
        self.build()
        rolling = self.ask("mile")
        self.assertEqual(
            [s["elapsed_s"] for s in rolling["splits"]], [20, 40, 80, 160, 240, 320, 321.87]
        )
        self.assertEqual(rolling["last_minus_first_400_s"], 0)
        self.assertEqual(rolling["kind"], "rolling recorded distance")
        self.assertEqual(self.ask("history", days=0, distance_m=1600)["best"]["seconds"], 320)
        self.assertEqual(self.ask("history", days=0, by="m", seconds=20)["best"]["m"], 100)
        self.assertIn("error", self.ask("track"))
        self.assertIn("error", self.ask("gap"))
        self.assertEqual(self.ask("load", date="2025-01-15")["periods"][0]["fast_s"], 400)

    def test_work_laps_exclude_recovery_and_next_interval(self):
        self.build(repeats=(20, 50), hr=lambda t: 150 + max(0, 10 - abs(45 - t)))
        work = self.ask("reps", sensitivity=True)
        self.assertEqual(len(work), 2)
        self.assertEqual(work[0]["hr_end_30_60_90"], [155, None, None, None])
        self.assertEqual(work[0]["hr_peak_bpm_delay_s"], [160, 5])
        self.assertEqual(work[0]["shift_m_minus2_to_plus2"], [100] * 5)
        self.assertIsNone(self.ask("reps", starts=[20])[0]["hr_end_30_60_90"][1])
        data = store.load(self.c, self.meta["id"])
        data["laps"][1]["intensity"] = 4
        self.assertEqual(metrics.work_starts(data, 20), [20])

    def test_stop_inside_recovery_and_paused_window(self):
        self.build(stops=[(40, 55)])
        self.assertIsNone(self.ask("reps", starts=[10])[0]["hr_end_30_60_90"][1])
        self.assertTrue(self.ask("window", a=42, b=50)["quality"]["pause"])
        self.assertIn("error", self.ask("reps", starts=[35])[0])
        self.assertIn("error", self.ask("mile", a=0, b=370))
        self.assertEqual(self.ask("curve", seconds=[60])[0]["t"], 55)

    def test_smart_recording_and_partial_channels(self):
        self.build(steps=2)
        window = self.ask("window", a=0, b=20)
        self.assertTrue(window["quality"]["gap"])
        self.assertIsNone(window["hr"])
        self.assertEqual(window["quality"]["fraction"]["W"], 0.5)
        self.assertEqual(self.meta["flags"], ["sparse_or_gap"])
        self.assertIn("error", self.ask("curve", seconds=[20])[0])

    def test_single_sample_does_not_look_complete(self):
        self.build(missing=range(11, 30))
        lap = self.ask("laps")[0]
        self.assertEqual(lap["quality"]["valid"]["gct"], 1)
        self.assertEqual(lap["quality"]["fraction"]["gct"], 0.05)
        self.assertIsNone(lap["gct"])
        self.assertEqual(self.ask("fields")["channels"]["gct"]["valid"], 382)
        summary = self.ask(
            "aggregate",
            since="2025-01-01",
            date="2025-01-15",
            block_s=20,
            filters={"grade_pct": [4, 4]},
            cols=["W_per_bpm", "gct"],
        )
        self.assertEqual(summary["matched"], 20)
        self.assertEqual(summary["metrics"]["gct"]["n"], 18)
        self.assertEqual(summary["metrics"]["W_per_bpm"]["median"], 2)

    def test_outdoor_laps_are_matched_only_by_profile_and_direction(self):
        self.build(repeats=(10, 80, 150, 220, 290), gps=True)
        data = store.load(self.c, self.meta["id"])
        for start, reverse in ((10, False), (80, True), (150, False), (220, True)):
            for i, row in enumerate(data["r"][start : start + 21]):
                row["position"] = [(20 - i if reverse else i) * 5 / 111195, 0]
        self.c.execute("UPDATE runs SET data=?", (zlib.compress(json.dumps(data).encode()),))
        answer = self.ask("hills")
        self.assertEqual(answer["matched_groups"], [[1, 3], [2, 4]])
        self.assertEqual(answer["unpaired"], [5])
        self.assertNotIn('"position"', json.dumps(answer))
        self.assertNotIn("latitude", json.dumps(answer))

    def test_treadmill_only_uses_logged_incline(self):
        self.build(indoor=True, calibrated=2200)
        self.assertIn("calibration_difference", self.meta["flags"])
        self.assertIsNone(self.ask("window")["grade_pct"])
        self.assertIn("error", self.ask("treadmill"))
        self.assertIn("error", self.ask("hills"))
        self.assertEqual(
            self.ask(
                "aggregate", since="2025-01-01", date="2025-01-15", filters={"grade_pct": [-100, 100]}
            )["matched"],
            0,
        )

    def test_matched_speed_drift_and_energy_limitations(self):
        self.build(hr=lambda t: 150 if t <= 200 else 160)
        drift = self.ask("fitness", warmup_s=0)
        self.assertEqual(drift["power_hr_change_pct"], -6.25)
        self.assertIn("heart_rate", drift["unknown_or_unmatched"])
        self.assertIn("shoe", drift["unknown_or_unmatched"])
        self.assertIn("error", self.ask("fitness", warmup_s=300))

    def test_cross_run_matching_keeps_local_conditions_private(self):
        self.build(gps=True)
        second = self.path.with_name("next.fit")
        second.write_bytes(
            fit(start=START + 86400, power=330, gps=True, hr=lambda t: 150 if t <= 90 else 170)
        )
        later = store.ingest(self.c, second)
        first = {"id": self.meta["id"], "a": 0, "b": 120}
        last = {"id": later["id"], "a": 0, "b": 120}
        manage.annotate(
            self.c, first["id"], {"shoe": "private1", "surface": "road", "temperature_c": 18}
        )
        manage.annotate(self.c, last["id"], {"shoe": "private2", "surface": "road", "temperature_c": 25})
        out = self.ask("matched", segments=[first, last])
        self.assertEqual(out["paired"], 3)
        self.assertEqual(out["excluded"], {"heart_rate": 1})
        self.assertEqual(out["metrics"]["W_per_bpm"]["delta"]["median"], 0.2)
        self.assertEqual(out["different"], ["shoe", "temperature_c"])
        self.assertIn("sensor", out["unknown"])
        self.assertNotIn("private", json.dumps(out))
        self.assertNotIn("position", json.dumps(out))
        shifted = self.ask("matched", segments=[first, {**last, "a": 10, "b": 130}])
        self.assertEqual(shifted["excluded"], {"route_or_profile": 4})
        for segments in ([first, first], [first], [first, {**last, "url": "unsupported"}]):
            self.assertIn("error", engine.answer(self.c, dict(op="matched", segments=segments)))

    def test_strict_bounds_and_no_arbitrary_fields(self):
        self.build()
        for q in (
            {"op": "samples", "a": 0, "b": 60},
            {"op": "window", "cols": ["position"]},
            {
                "op": "aggregate",
                "since": "2025-01-01",
                "date": "2025-01-15",
                "filters": {"hr": [100, float("inf")]},
            },
            {"op": "compare", "queries": [{"op": "capabilities"}] * 5},
            {"op": "window", "id": "1", "sql": "no"},
            {"op": "week", "calendar": True, "days": 8},
            {"op": "capabilities", "extra": "hidden"},
            {"op": "reps", "starts": [11, 11]},
        ):
            self.assertIn("error", engine.answer(self.c, q), q)
        self.assertEqual(
            engine.answer(
                self.c,
                {
                    "op": "compare",
                    "queries": [{"op": "samples", "a": 0, "b": 59, "cols": metrics.FIELDS}] * 4,
                },
            ),
            {"error": "narrow query"},
        )
