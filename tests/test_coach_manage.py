"""Local-only operations, revisions and restart behavior on synthetic data."""

import datetime as dt
import hashlib
import io
import json
import os
import tempfile
import time
import unittest
from contextlib import closing, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from coach_service import engine, manage, store
from coach_service import garmin_hook as hook
from tests.coach_support import START, Garmin, activity, fit

DAY = dt.date(2025, 1, 15)


class Management(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)
        self.root = self.state / "coach" / "inbox"
        self.root.mkdir(parents=True)
        self.run = self.root / "one.fit"
        self.c = store.db(self.root.parent / "coach.db")
        self.addCleanup(self.c.close)
        self.now = int(time.time())

    def scan(self, **kwargs):
        self.run.write_bytes(fit(**kwargs))
        store.scan(self.c, self.root)

    def sync(self, client):
        with closing(hook.queue(self.root)) as q:
            hook.reconcile(q, client, DAY, DAY, self.now)
            for row in q.execute("SELECT * FROM exports WHERE status='pending'").fetchall():
                hook.download(q, client, self.root, row, self.now)
        return store.scan(self.c, self.root)

    def test_correction_from_download_requires_exact_revision_even_after_restart(self):
        self.sync(Garmin())
        manage.annotate(self.c, str(START), {"shoe": "A"})
        self.sync(Garmin([{**activity(), "lastUpdated": "changed"}], fit(power=420)))
        info = manage.inspect_queue(self.c, self.root)
        self.assertEqual(info["indexed"], 0)
        issue = info["issues"][0]
        self.assertEqual(issue["status"], "review")
        self.assertEqual(issue["previous"], hashlib.sha256(fit()).hexdigest())
        self.assertEqual(issue["candidate"], hashlib.sha256(fit(power=420)).hexdigest())
        with self.assertRaises(ValueError):
            manage.approve(self.c, self.root, issue["file"], "unknown", issue["candidate"])
        with closing(store.db(self.root.parent / "coach.db")) as c:
            manage.approve(c, self.root, issue["file"], issue["previous"], issue["candidate"])
            self.assertEqual(engine.answer(c, {"op": "window"})["result"]["W"], 420)
            self.assertIsNone(c.execute("SELECT 1 FROM annotations").fetchone())
            self.assertEqual(store.scan(c, self.root), 0)

    def test_retry_is_specific_and_does_not_clear_rate_limit(self):
        self.scan()
        self.run.write_bytes(b"bad")
        store.scan(self.c, self.root)
        with self.assertRaises(ValueError):
            manage.retry(self.c, self.root, filename="../one.fit")
        manage.retry(self.c, self.root, filename="one.fit")
        self.assertEqual(self.c.execute("SELECT attempts FROM imports").fetchone()[0], 0)
        with closing(hook.queue(self.root)) as q, q:
            hook.enqueue(q, hook.source(activity()))
            q.execute("UPDATE exports SET attempts=6,status='quarantine'")
            hook._set(q, "blocked_until", self.now + 3600)
        manage.retry(self.c, self.root, gid="42")
        status = manage.inspect_queue(self.c, self.root)
        self.assertEqual(status["downloads"], {"pending": 1})
        self.assertEqual(status["blocked_until"], store.utc(self.now + 3600))

    def test_original_retained_and_unrelated_inventory_does_not_force_redecode(self):
        self.scan()
        self.assertEqual(self.c.execute("SELECT fit FROM originals").fetchone()[0], fit())
        self.assertEqual(self.sync(Garmin([])), 0)
        self.assertEqual(self.sync(Garmin([activity(99, kind="cycling")])), 0)
        self.assertEqual(self.sync(Garmin()), 2)
        self.assertEqual(self.sync(Garmin()), 0)
        self.assertEqual(self.c.execute("SELECT count(*) FROM runs").fetchone()[0], 1)
        self.assertEqual(self.sync(Garmin([])), 1)
        self.assertEqual(self.c.execute("SELECT count(*) FROM runs").fetchone()[0], 0)

    def test_offline_week_preserves_history_with_stale_coverage(self):
        self.sync(Garmin())
        with patch.object(store.time, "time", return_value=self.now + 9 * 86400):
            out = engine.answer(self.c, dict(op="week", date=str(DAY), days=1))
            self.assertTrue(out["stale"])
            self.assertEqual(out["coverage"], "partial")
            self.assertEqual(out["m"], 2000)
            self.assertIsNone(
                engine.answer(self.c, dict(op="load", date=str(DAY)))["periods"][0]["streak_days"]
            )
        self.now += 9 * 86400
        self.sync(Garmin())
        self.assertEqual(store.coverage(self.c, DAY, DAY)["coverage"], "complete")

    def test_cli_annotations_and_diary(self):
        self.run.write_bytes(fit())

        def cli(*args):
            output = io.StringIO()
            with patch.dict(os.environ, STATE_DIR=str(self.state)), redirect_stdout(output):
                manage.main(args)
            return json.loads(output.getvalue())

        self.assertEqual(cli("scan")["processed"], 1)
        self.assertEqual(cli("status")["indexed"], 1)
        f = self.state / "observations.json"
        track = {
            "lane": 2,
            "marks_s": [0, 20.2, 40, 80, 160, 240, 322, 324],
            "planned_rest_s": 60,
            "actual_rest_s": 90,
        }
        f.write_text(json.dumps({"track": track}))
        self.assertEqual(cli("annotate", str(START), str(f))["saved_fields"], ["track"])
        result = engine.answer(self.c, {"op": "track"})["result"]
        self.assertEqual(result["fade_400_s"], 2)
        self.assertEqual(result["mile_s"], 324)
        f.write_text('{"sleep_h":7,"hrv_ms":50,"patellar_next_morning":3,"swelling":false}')
        cli("recovery", str(DAY), "--json", str(f))
        summary = cli("recovery", str(DAY + dt.timedelta(days=1)))
        self.assertEqual(summary["prior_28_days"]["hrv_ms"], {"n": 1, "median": 50})
        self.assertTrue((self.state / "coach-private" / "observations.db").is_file())
        self.assertNotIn("patellar", str(engine.answer(self.c, {"op": "load", "date": str(DAY)})))
        self.assertNotIn("recovery", engine.OPS)
        with self.assertRaises(ValueError):
            manage.diary(self.state, str(DAY), {"text": "not accepted"})

    def test_reject_invalid_observations_and_belt_overlaps(self):
        self.scan(indoor=True)
        for notes in (
            {"surface": "unknown"},
            {"rpe": True},
            {"private": "untyped"},
            {"shoe": "https://example.test"},
            {"track": {"lane": 1, "marks_s": [0] * 8}},
            {"belt": [[0, 50, 3, 4], [49, 60, 4, 3]]},
            {"belt": [[0, 401, 5, 0]]},
            {"calibrated_m": 2300},
        ):
            with self.assertRaises(ValueError):
                manage.annotate(self.c, str(START), notes)
        manage.annotate(
            self.c, str(START), {"belt": [[0, 60, 5, 4], [60, 90, 3, 2]], "calibrated_m": 2000, "rpe": 7}
        )
        result = engine.answer(self.c, {"op": "treadmill"})["result"]
        self.assertEqual(result["segments"][1]["belt_m"], 90)
        self.assertEqual(result["calibrated_m"], 2000)
        manage.annotate(self.c, str(START), {})
        self.assertIn("error", engine.answer(self.c, {"op": "treadmill"})["result"])

    def test_cached_bests_and_distinct_distance_inputs(self):
        self.scan()
        with patch("coach_service.analysis.load", side_effect=AssertionError("must use cached effort")):
            for criterion in (
                dict(distance_m=1609.344),
                dict(distance_m=1600),
                dict(seconds=20, by="m"),
                dict(seconds=300),
            ):
                self.assertEqual(
                    engine.answer(self.c, dict(op="history", days=0, **criterion))["usable"], 1
                )
        with patch("coach_service.analysis.load", wraps=store.load) as fetch:
            engine.answer(self.c, dict(op="history", days=0, distance_m=1609.34))
            fetch.assert_called_once()
