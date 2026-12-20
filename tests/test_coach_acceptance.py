"""Original acceptance guarantees, exercised through the integrated package."""

import json
import sqlite3
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest.mock import patch

from coach_service import bridge, engine, store


def fixture(c, id="1", date="2026-12-15", stops=(), missing=()):
    rows = [
        dict(t=i, m=i * 5, z=i / 5, hr=150, W=300, spm=180, gct=None if i in missing else 230)
        for i in range(401)
    ]
    data = dict(r=rows, stops=list(stops), laps=[dict(t=0, s=20, n=1, m=100, timer=20)])
    meta = dict(id=id, date=date, m=2000, timer=400, gain=80)
    c.execute(
        "insert into runs values(?,?,?,?)",
        (id, json.dumps(meta), zlib.compress(json.dumps(data).encode()), id),
    )


class Release(unittest.TestCase):
    def setUp(self):
        self.c = engine.db(":memory:")
        self.addCleanup(self.c.close)
        fixture(self.c, stops=[30], missing=range(1, 20))

    def ask(self, **q):
        return engine.answer(self.c, q)

    def test_transient_index_failure_retried(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "a.fit"
            p.write_bytes(b"placeholder")
            with patch.object(
                store, "ingest", side_effect=[sqlite3.OperationalError("busy"), None]
            ) as mock:
                store.scan(self.c, Path(tmp), importer=mock)
                store.scan(self.c, Path(tmp), importer=mock)
                self.assertEqual(
                    mock.call_count,
                    2,
                    "retry first transient error on next scan or test scheduled retry",
                )

    def test_partial_week_cannot_look_complete(self):
        v = self.ask(op="week", date="2026-12-15")
        self.assertTrue(v.get("coverage") or v.get("error"), v)

    def test_no_data_is_unknown(self):
        v = self.ask(op="week", date="2026-12-31")
        self.assertTrue(v.get("error") or v.get("coverage") or v.get("m") is None, v)

    def test_lap_with_one_valid_sample(self):
        v = self.ask(op="laps")["result"][0]
        self.assertTrue(v.get("missing", {}).get("gct") == 19 or v.get("gct") is None, v)

    def test_recovery_across_stop(self):
        v = self.ask(op="reps", starts=[0], duration=20)["result"][0]
        self.assertTrue(v.get("recovery_flags") or v["hr_end_30_60_90"][1] is None, v)

    def test_do_not_match_overlapping_reps(self):
        v = self.ask(op="reps", starts=[0, 1], duration=20)
        self.assertTrue(v.get("error") or v.get("warnings"), v)

    def test_do_not_invent_complete_rep(self):
        v = self.ask(op="reps", starts=[20], duration=20)["result"][0]
        self.assertTrue(v.get("error") or (v.get("peak5_W") is None and not v.get("continuous")), v)

    def test_same_day_disambiguation(self):
        fixture(self.c, id="2")
        self.assertEqual(set(self.ask(op="mile", date="2026-12-15")["ids"]), {"1", "2"})

    def test_no_mile_over_stop(self):
        self.assertIn("error", self.ask(op="mile", a=0, b=330)["result"])

    def test_tiny_windows_capped(self):
        self.assertIn("error", self.ask(op="samples", a=0, b=60))

    def test_metric_allowlist(self):
        self.assertIn("error", self.ask(op="window", cols=["latitude"]))

    def test_date_format_unambiguous(self):
        v = self.ask(op="recent", date="20260101")
        self.assertTrue("error" in v or v == [], v)

    def test_rid_bound_to_immutable_request(self):
        # Replaying a request against changed history must not silently change the answer.
        q = '{"op":"recent","rid":"repeat01"}'
        a = bridge.handle(self.c, q)
        fixture(self.c, id="2", date="2026-12-16")
        b = bridge.handle(self.c, q)
        self.assertTrue(b.get("error") or b["data"] == a["data"])


if __name__ == "__main__":
    unittest.main()
