"""Analytical invariants on known distance/time signals, without a provider."""

import datetime as dt
import json
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

from coach_service import dashboard, engine, store
from coach_service.api import query
from coach_service.discovery import GUIDE
from coach_service.mcp import schemas
from tests.coach_support import START, fit

END = "2025-01-15"
BASE = "2024-07-15"
GAP = (dt.date.fromisoformat(END) - dt.date.fromisoformat(BASE)).days


class Trends(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.state = SimpleNamespace(state_dir=self.root)
        path = self.root / "coach"
        path.mkdir()
        self.dbfile = path / "coach.db"

    def record(self, ago, **kwargs):
        p = self.root / f"r{ago}.fit"
        p.write_bytes(fit(start=START - 86400 * ago, **kwargs))
        with closing(store.db(self.dbfile)) as conn:
            return store.ingest(conn, p)["id"]

    def ask(self, op, **params):
        reply, status = query(self.state, dict(op=op, **params))
        self.assertLess(len(store.compact(reply).encode()), 8192)
        self.assertEqual(status, 200, reply)
        self.assertNotIn("error", reply["data"])
        return reply["data"]

    def test_all_queries_discoverable_without_unavailable_channels(self):
        self.assertEqual(set(GUIDE), set(engine.OPS))
        self.assertEqual(self.ask("capabilities")["index"]["runs"], 0)
        self.record(0, missing=range(401))
        data = self.ask("capabilities")
        self.assertEqual(data["index"]["runs_with_channel"]["hr"], 1)
        self.assertNotIn("gct", data["index"]["runs_with_channel"])
        self.assertEqual(set(data["operations"]), set(engine.OPS))
        fields = schemas()["query"]["properties"]
        for op in engine.OPS:
            topic = self.ask("capabilities", topic=op)
            self.assertEqual(set(topic["parameters"]), engine.OPS[op])
            self.assertFalse(set(topic["parameters"]) - fields.keys())
            self.assertFalse(set(topic["example"]) - engine.OPS[op] - {"op"})
            self.assertEqual(topic["example"]["op"], op)

    def test_exact_morning_and_missing_day(self):
        self.record(0, gps=True)
        self.assertEqual(self.ask("brief", date=END, part="morning")["runs"][0]["means"]["gct"], 220)
        # No fallback to the previous date, even when the cache is empty.
        (self.root / "dashboard_data.json").write_text('{"activities":[]}')
        self.assertFalse(self.ask("brief", date="2025-01-16")["runs"])
        self.assertFalse(self.ask("brief", date=END, part="evening")["runs"])

    def test_calendar_six_month_comparison_and_independent_counts(self):
        self.record(GAP, hr=160, power=320, gps=True)
        self.record(0, hr=150, power=330, gps=True, missing=range(401))
        result = self.ask("progress", months_ago=6, days=1, date=END)
        self.assertEqual(result["periods"][0]["range"], [BASE, BASE])
        cell = result["groups"][0]
        self.assertEqual(cell["center"], [5, 4])
        self.assertEqual(cell["metrics"]["hr"][:5], [160, 150, -10, 1, 1])
        self.assertEqual(cell["metrics"]["W_per_bpm"][:5], [2.0, 2.2, 0.2, 1, 1])
        self.assertEqual(cell["metrics"]["gct"][:5], [220, None, None, 1, 0])
        strict = self.ask("progress", months_ago=6, date=END, min_runs=2)
        self.assertEqual(strict["group_count"], 0)

    def test_progress_rejects_wrong_grade_indoor_gap_and_missing_speed(self):
        self.record(GAP, seconds=360)
        self.record(0, seconds=360, incline=0.07)
        self.record(1, seconds=360, indoor=True)
        self.record(2, seconds=360, stops=[(315, 330)])
        r = self.ask("progress", date=END, months_ago=6)
        self.assertEqual(r["groups"], [])
        self.assertEqual(r["periods"][1]["counts"]["wrong_surface_runs"], 1)
        self.assertEqual(r["periods"][1]["counts"]["interrupted"], 1)

    def test_one_vote_per_run_and_paired_regression(self):
        self.record(0, seconds=240, hr=150, power=300)
        self.record(1, seconds=60, hr=140, power=280)
        self.record(2, seconds=60, hr=130, power=260)
        req = dict(
            date=END, since="2025-01-01", block_s=60, cols=["hr", "W"], pair=["hr", "W"], stats=["mean"]
        )
        r = self.ask("aggregate", **req)
        self.assertEqual(r["matched"], 6)
        self.assertEqual(r["metrics"]["hr"]["mean"], 145)
        r = self.ask("aggregate", **req, weight="run", group_by="speed", bins=[3, 4, 5])
        self.assertEqual(len(r["groups"]), 1)
        row = r["groups"][0]
        self.assertEqual(row["key"], [4, 5])
        self.assertEqual(row["metrics"]["hr"]["mean"], 140)
        self.assertEqual(row["relationship"]["n"], 3)
        self.assertEqual(row["relationship"]["pearson_r"], 1)
        self.assertEqual(row["relationship"]["slope"], 2)
        self.assertEqual(
            self.ask("aggregate", **req, group_by="day", limit=1, offset=1)["groups"][0]["key"],
            "2025-01-14",
        )

    def test_hr_lag_cannot_bridge_pause(self):
        self.record(0, seconds=120, stops=[(38, 40)])
        r = self.ask("aggregate", date=END, since=END, block_s=30, lag_s=90, cols=["hr"])
        self.assertEqual(r["matched"], 0)
        self.assertEqual(r["interrupted"], 4)

    def test_automatic_hill_pairing_no_matching_by_effort_alone(self):
        old = self.record(GAP, gps=True, repeats=(60, 180))
        new = self.record(0, gps=True, repeats=(60, 180), power=330)
        self.record(1, gps=True, repeats=(130, 255))
        self.record(2, gps=False, repeats=(60, 180))
        out = self.ask("hill_history", date=END)
        self.assertEqual(out["pairs"], 2)
        self.assertEqual(out["periods"][1]["counts"]["insufficient_positions"], 2)
        self.assertEqual(out["unpaired"], [0, 2])
        self.assertEqual(out["metrics"]["W"]["delta"]["median"], 30)
        self.assertEqual([x["id"] for x in out["examples"][0]], [old, new])
        self.assertNotIn('"position":', json.dumps(out))

    def test_peak_distinguishes_prior_from_recent_and_excludes_indoor(self):
        self.record(GAP, speed=5.5)
        self.record(0, speed=5)
        self.record(1, speed=7, indoor=True)
        r = self.ask("peak", date=END)
        self.assertEqual(r["best"]["mile_s"]["recent"]["value"], 321.87)
        self.assertEqual(r["best"]["1600m_s"]["recent"]["value"], 320)
        self.assertEqual(r["target"]["recent_minus_target_s"], 21.87)
        self.assertEqual(r["counts"]["other_surface"], 1)
        self.assertLess(r["best"]["mile_s"]["prior"]["value"], 300)
        self.assertEqual(r["prior_coverage"], "unverified")

    def test_dashboard_calendar_boundaries_do_not_leak_provider_text(self):
        data = {
            "activities": [
                dict(
                    date=d,
                    type="Run",
                    name="private",
                    url="private",
                    distance=1000,
                    moving_time=300,
                    avg_fitness="private",
                    avg_efficiency_factor=2.0,
                )
                for d in ["2024-12-29", "2024-12-30", "2025-01-01"]
            ]
        }
        out = dashboard.report(data, dict(op="timeline", days=7, group_by="week"), dt.date(2025, 1, 1))
        self.assertEqual([row["m"] for row in out["periods"]], [2000, 1000])
        self.assertEqual(out["periods"][0]["moving_pace_s_mi"], 482.8)
        self.assertNotIn("private", str(out))
        self.assertIsNone(out["highest_median_fitness"])

    def test_bad_arguments_fail_closed(self):
        bad = [
            dict(op="aggregate", since=END, date=END, **v)
            for v in (
                dict(weight="sample"),
                dict(bins=[1, 3]),
                dict(group_by="hr", bins=[1, 1]),
                dict(group_by="position", bins=[1, 2]),
                dict(pair=["W", "position"]),
                dict(offset=2),
                dict(filters={"hr": [True, 170]}),
            )
        ]
        bad += [
            dict(op="progress", baseline=END, date=END),
            dict(op="progress", days=31, months_ago=1, date="2025-03-30"),
            dict(op="peak", target_s=True),
            dict(op="capabilities", topic="exec"),
            dict(op="brief", part="night"),
            dict(op="hill_history", duration=600),
            dict(op="progress", cols=["position"]),
        ]
        for q in bad:
            self.assertEqual(query(self.state, q)[1], 400, q)
