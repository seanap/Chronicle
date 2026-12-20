import datetime as dt
import json
import tempfile
import unittest
import zlib
from contextlib import closing
from pathlib import Path

from coach_service.bridge import handle
from coach_service.engine import answer, query
from coach_service.garmin_hook import export_run, queue, tick
from coach_service.metrics import best, mile
from coach_service.store import db
from tests.coach_support import Garmin, activity


class Checks(unittest.TestCase):
    def setUp(self):
        self.c = db(":memory:")
        self.addCleanup(self.c.close)
        self.d = dict(
            r=[dict(t=i, m=5 * i, z=i * 0.2, hr=150, W=300, spm=180, gct=220) for i in range(401)],
            stops=[],
            laps=[],
        )
        self.c.execute(
            "insert into runs values(?,?,?,?)",
            (
                "1",
                json.dumps(dict(id="1", date="2026-12-15", m=2000, timer=400, gain=80)),
                zlib.compress(json.dumps(self.d).encode()),
                "h",
            ),
        )

    def test_windows(self):
        self.assertEqual(query(self.c, dict(op="mile"))["result"]["mile_s"], 321.87)
        rep = query(self.c, dict(op="reps", starts=[10]))["result"][0]
        self.assertEqual((rep["m"], rep["fast5_m"], rep["peak5_W"]), (100, 25, 300))
        self.assertEqual(query(self.c, dict(op="week", date="2026-12-15"))["m"], 2000)

    def test_gaps(self):
        self.d["stops"] = [200]
        self.assertIn("error", mile(self.d, 0, 400, []))
        self.d["stops"] = []
        del self.d["r"][200]
        self.assertIn("error", best(self.d, 0, 400, 300, "W", ["W"]))

    def test_missing(self):
        self.d["r"][1]["W"] = None
        self.assertIn("error", best(self.d, 0, 5, 5, "W", ["W"]))

    def test_limits(self):
        for q in [
            dict(op="sql"),
            dict(op="samples", b=61),
            dict(op="window", cols=["latitude"]),
            dict(op="window", a=-1),
            dict(op="recent", limit=90),
            dict(op="week", sql="x"),
        ]:
            self.assertIn("error", answer(self.c, q))

    def test_response(self):
        self.assertEqual(handle(self.c, '{"rid":"test01","op":"mile"}')["rid"], "test01")
        with self.assertRaises(ValueError):
            handle(self.c, '{"rid":"../","op":"mile"}')

    def test_hook(self):
        with tempfile.TemporaryDirectory() as p, closing(queue(Path(p))) as conn:
            client = Garmin()
            export_run(client, activity(), root=Path(p))
            self.assertFalse(client.calls)
            tick(conn, Path(p), lambda: client, now=1736956800, since=dt.date(2025, 1, 15))
            self.assertEqual(next(Path(p).glob("garmin-42-*.zip")).read_bytes(), client.blob)


if __name__ == "__main__":
    unittest.main()
