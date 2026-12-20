import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from coach_service import bridge, engine, store
from tests.test_coach_acceptance import fixture


class V2(unittest.TestCase):
    def setUp(self):
        self.c = engine.db(":memory:")
        fixture(self.c)
        self.addCleanup(self.c.close)

    def test_filter(self):
        q = dict(
            op="aggregate",
            since="2026-12-01",
            date="2026-12-31",
            filters={"grade_pct": [3, 5]},
            cols=["W", "W_per_bpm"],
            block_s=20,
            exclude_m=500,
        )
        r = engine.answer(self.c, q)
        self.assertEqual(r["matched"], 15)
        self.assertEqual(r["metrics"]["W_per_bpm"]["median"], 2)
        q["filters"] = {"temperature": [30, 60]}
        self.assertIn("error", engine.answer(self.c, q))

    def test_slots(self):
        ids = {k: k for k in ["Ask", "Answer", "Pip Ask", "Pip Answer"]}
        writes = {}
        last = {}
        with (
            patch.object(
                bridge,
                "read",
                side_effect=lambda s, f: json.dumps(
                    dict(op="recent", rid="pip_001" if "Pip" in f else "web_001")
                ),
            ),
            patch.object(bridge, "private", return_value={}),
            patch.object(bridge, "write", side_effect=lambda s, f, x: writes.update({f: x})),
        ):
            for prefix in ("", "Pip "):
                self.assertTrue(bridge.exchange(self.c, None, ids, prefix, last, index=self.c))
                self.assertFalse(bridge.exchange(self.c, None, ids, prefix, last, index=self.c))
        self.assertEqual(writes["Pip Answer"]["rid"], "pip_001")
        self.assertEqual(writes["Answer"]["rid"], "web_001")

    def test_persistence(self):
        with tempfile.TemporaryDirectory() as root:
            f = Path(root) / "db"
            c = engine.db(f)
            raw = '{"rid":"web_002","op":"recent"}'
            first = bridge.handle(c, raw)
            c.close()
            c = engine.db(f)
            fixture(c)
            self.assertEqual(bridge.handle(c, raw), first)
            self.assertIn("error", bridge.handle(c, raw.replace("recent", "week")))
            c.close()

    def test_lap_detection(self):
        self.assertEqual(engine.answer(self.c, dict(op="reps"))["result"][0]["first5_m"], 25)

    def test_failed_import_visible(self):
        with tempfile.TemporaryDirectory() as root:
            (Path(root) / "bad.fit").write_bytes(b"broken")
            store.scan(self.c, Path(root))
            self.assertEqual(bridge.snapshot(self.c)["failed_imports"], 1)

    def test_coverage(self):
        self.assertIsNone(engine.answer(self.c, dict(op="week", date="2026-12-31"))["m"])
        self.assertIn("aggregate", engine.answer(self.c, dict(op="capabilities"))["operations"])
