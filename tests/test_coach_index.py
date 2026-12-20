"""Original-byte identity, bounded backfill and source reconciliation."""

import datetime as dt
import hashlib
import io
import json
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

import fitdecode
from garminconnect import Garmin as SDK

from coach_service import engine, store
from coach_service import fit as reader
from coach_service import garmin_hook as hook
from tests.coach_support import START, Garmin, activity, archive, fit

DAY = dt.date(2025, 1, 15)
NOW = int(time.time())


class Decoder(unittest.TestCase):
    def test_compare_independent_decoder(self):
        for options in ({}, {"big": True}, {"compressed": True}, {"big": True, "compressed": True}):
            with self.subTest(options=options):
                payload = fit(**options)
                meta, parsed = reader.parse(payload)
                with fitdecode.FitReader(
                    io.BytesIO(payload), check_crc=fitdecode.CrcCheck.RAISE
                ) as stream:
                    frames = [frame for frame in stream if isinstance(frame, fitdecode.FitDataMessage)]
                rows = [frame for frame in frames if frame.name == "record"]
                session = next(frame for frame in frames if frame.name == "session")
                self.assertEqual(session.get_value("total_distance"), meta["m"])
                self.assertEqual(session.get_value("start_time").isoformat(), meta["utc"])
                self.assertEqual(len(rows), len(parsed["r"]))
                for index in (0, 1, 31, 32, 33, 399, 400):
                    x = rows[index]
                    ours = parsed["r"][index]
                    self.assertEqual(
                        x.get_value("timestamp").timestamp() - reader.EPOCH - START, ours["t"]
                    )
                    for source, target in (
                        ("power", "W"),
                        ("distance", "m"),
                        ("stance_time", "gct"),
                        ("stance_time_balance", "balance"),
                        ("vertical_oscillation", "vo"),
                        ("enhanced_altitude", "z"),
                        ("enhanced_speed", "speed"),
                    ):
                        self.assertAlmostEqual(x.get_value(source), ours[target])
                    self.assertAlmostEqual(x.get_value("step_length") / 1000, ours["step"])
                    self.assertEqual(
                        2 * (x.get_value("cadence") + x.get_value("fractional_cadence")), ours["spm"]
                    )

    def test_data_boundaries_and_developer_fields(self):
        self.assertEqual(reader.parse(fit(developer=True)), reader.parse(fit()))
        payload = fit()
        for data in (
            payload[:-1],
            payload[:-2] + b"\0\0",
            b"bad",
            fit(extra_session=True),
            archive(payload, second=True),
        ):
            with self.assertRaises(ValueError):
                reader.parse(data)
        with self.assertRaises(reader.ExcludedSport):
            reader.parse(fit(sport=2))
        self.assertEqual(reader.original(archive(payload, "../ignored.FIT")), payload)

    def test_travel_and_dst(self):
        def run_at(iso, offset):
            count = int(dt.datetime.fromisoformat(iso).timestamp()) - reader.EPOCH
            return reader.parse(fit(start=count, offset=offset))[0]

        abroad = run_at("2025-01-15T23:40:00+00:00", 9 * 3600)
        self.assertEqual(abroad["date"], "2025-01-16")
        from zoneinfo import ZoneInfo

        with patch.object(reader, "TZ", ZoneInfo("America/New_York")):
            before = run_at("2025-03-09T06:58:00+00:00", -4 * 3600)
            self.assertTrue(before["start"].endswith("-05:00"))
            self.assertTrue(run_at("2025-11-02T06:02:00+00:00", -5 * 3600)["start"].endswith("-05:00"))


class Archive(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)
        self.root = self.path / "inbox"
        self.root.mkdir()
        self.c = store.db(self.path / "coach.db")
        self.addCleanup(self.c.close)

    def sync(self, client, now=NOW):
        with closing(hook.queue(self.root)) as q:
            hook.reconcile(q, client, DAY, DAY, now)
            for row in q.execute("select * from exports where status='pending'").fetchall():
                hook.download(q, client, self.root, row, now)
        store.scan(self.c, self.root)

    def summary(self):
        return engine.answer(self.c, dict(op="coverage", since=str(DAY), date=str(DAY)))

    def test_source_reconciliation_removal_restart_and_exclusion(self):
        client = Garmin([activity(), activity(99, kind="cycling")])
        self.sync(client)
        summary = self.summary()
        self.assertEqual(summary["coverage"], "complete", summary)
        self.assertEqual(summary["excluded"], 1)
        self.sync(client)
        self.assertEqual(client.calls, ["42"])
        client.items = []
        self.sync(client)
        self.assertEqual(self.summary()["removed"], 2)
        self.assertEqual(self.summary()["indexed_runs"], 0)
        self.assertTrue(list(self.root.glob("*.zip")))
        self.assertIsNone(engine.answer(self.c, {"op": "week", "date": str(DAY)})["m"])
        self.sync(Garmin())
        self.assertEqual(self.summary()["indexed_runs"], 1)

    def test_same_bytes_raw_zip_and_missing_paths(self):
        payload = fit()
        raw = self.root / "raw.fit"
        zipped = self.root / "copy.zip"
        raw.write_bytes(payload)
        zipped.write_bytes(archive(payload))
        store.scan(self.c, self.root)
        self.assertEqual(self.summary()["duplicates"], 1)
        raw.unlink()
        store.scan(self.c, self.root)
        self.assertEqual(self.summary()["indexed_runs"], 1)
        zipped.unlink()
        store.scan(self.c, self.root)
        self.assertEqual(self.summary()["indexed_runs"], 0)
        self.assertTrue(self.c.execute("SELECT 1 FROM revisions WHERE action='withdrawn'").fetchone())

    def test_same_time_requires_versioned_review(self):
        p = self.root / "run.fit"
        raw = fit()
        p.write_bytes(raw)
        store.scan(self.c, self.root)
        revised = fit(power=400)
        p.write_bytes(revised + b"partial")
        store.scan(self.c, self.root)
        self.assertEqual(self.summary()["failed_imports"], 1)
        p.write_bytes(revised)
        store.scan(self.c, self.root)
        self.assertEqual(self.summary()["review_required"], 1)
        with self.assertRaises(store.NeedsReview):
            store.ingest(self.c, p, approve=("wrong", "revision"))
        store.ingest(self.c, p, approve=tuple(hashlib.sha256(b).hexdigest() for b in (raw, revised)))
        self.assertEqual(engine.answer(self.c, dict(op="window"))["result"]["W"], 400)
        self.assertEqual(
            self.c.execute("SELECT count(*) FROM revisions WHERE action='indexed'").fetchone()[0], 2
        )

    def test_incomplete_or_invalid_export_and_wrong_device_do_not_publish(self):
        with closing(hook.queue(self.root)) as q:
            with q:
                hook.enqueue(q, hook.source(activity()))
            for data in (
                b"PKmock",
                fit(seconds=399, distance=800),
                fit(sport=2),
                fit(start=START + 100),
                fit(product=789),
                fit(seconds=800, distance=2000),
            ):
                row = q.execute("SELECT * FROM exports").fetchone()
                self.assertFalse(hook.download(q, Garmin(blob=data), self.root, row, NOW))
            self.assertEqual(q.execute("SELECT status FROM exports").fetchone()[0], "quarantine")
        self.assertFalse(list(self.root.glob("*.zip")))
        self.assertFalse(list(self.root.glob("*.fit")))

    def test_unverified_device_cannot_be_complete(self):
        self.sync(Garmin([activity(product=None)]))
        self.assertEqual(self.summary()["coverage"], "partial")
        self.assertEqual(self.summary()["partial"], 1)

    def test_rate_limit_and_durable_backoff(self):
        error = RuntimeError("not logged")
        error.response = Mock(status_code=429)
        client = Garmin(blob=error)
        with closing(hook.queue(self.root)) as q:
            hook.reconcile(q, client, DAY, DAY, NOW)
            hook.download(q, client, self.root, q.execute("SELECT * FROM exports").fetchone(), NOW)
        with closing(hook.queue(self.root)) as q:
            factory = Mock(return_value=client)
            hook.tick(q, self.root, factory, now=NOW + 120)
            factory.assert_not_called()
            self.assertEqual(
                q.execute("SELECT attempts,retry FROM exports").fetchone()[:], (1, NOW + 3600)
            )
            client.blob = fit()
            client.items = []
            hook.tick(q, self.root, factory, now=NOW + 3601)
            self.assertEqual(q.execute("SELECT status FROM exports").fetchone()[0], "ready")
            self.assertEqual(len(client.calls), 2)

    def test_sdk_original_and_inventory_request_shape(self):
        real = SDK()
        real.connectapi = Mock(side_effect=[[activity()], []])
        real.download = Mock(return_value=archive(fit()))
        self.sync(real)
        self.assertEqual(self.summary()["indexed_runs"], 1)
        real.download.assert_called_once_with(real.garmin_connect_fit_download + "/42")
        self.assertEqual(real.connectapi.call_args_list[0].kwargs["params"]["startDate"], str(DAY))

    def test_repair_corrupt_download_after_restart(self):
        self.sync(Garmin())
        existing = next(self.root.glob("*.zip"))
        existing.write_bytes(b"broken")
        with closing(hook.queue(self.root)) as q:
            hook.audit_files(q, self.root, NOW + 86401)
            self.assertEqual(q.execute("SELECT status FROM exports").fetchone()[0], "pending")
        self.sync(Garmin(), NOW + 86402)
        self.assertEqual(reader.original(existing.read_bytes()), fit())
        self.assertEqual(self.summary()["indexed_runs"], 1)

    def test_bounded_backfill_and_reboot(self):
        now = START + reader.EPOCH
        client = Garmin([])
        with closing(hook.queue(self.root)) as q:
            hook.tick(q, self.root, lambda: client, now=now, since=DAY - 20 * hook.DAY)
            self.assertEqual(q.execute("select count(*) from days").fetchone()[0], 7)
        with closing(hook.queue(self.root)) as q:
            hook.tick(q, self.root, lambda: client, now=now + 301, since=DAY - 20 * hook.DAY)
            self.assertEqual(q.execute("select count(*) from days").fetchone()[0], 14)
            client.items = [activity(), activity()]
            with self.assertRaises(ValueError):
                hook.reconcile(q, client, DAY, DAY, now + 350)
            self.assertEqual(
                q.execute("select checked from days where day=?", (str(DAY),)).fetchone()[0], now
            )

    def test_simultaneous_sources_are_distinguishable(self):
        with closing(hook.queue(self.root)) as q:
            hook.reconcile(q, Garmin([activity(), activity(43, product=456)]), DAY, DAY, NOW)
            for row in q.execute("select * from exports").fetchall():
                client = Garmin(blob=fit(product=json.loads(row["spec"])["product"]))
                self.assertTrue(hook.download(q, client, self.root, row, NOW))
        store.scan(self.c, self.root)
        self.assertEqual(self.summary()["indexed_runs"], 2)
        identities = engine.answer(self.c, {"op": "window", "date": str(DAY)})["ids"]
        self.assertEqual(len(set(identities)), 2)
        for run_id in identities:
            self.assertIn("result", engine.answer(self.c, {"op": "window", "id": run_id}))

    def test_decoder_upgrade_and_old_kit_schema(self):
        with closing(sqlite3.connect(self.path / "legacy.db")) as old:
            old.executescript(
                "CREATE TABLE imports(path TEXT PRIMARY KEY,stamp TEXT,status TEXT,attempts INTEGER,retry INTEGER);"
                "CREATE TABLE replies(rid TEXT PRIMARY KEY,digest TEXT,result TEXT,created INTEGER);"
            )
        with closing(store.db(self.path / "legacy.db")) as migrated:
            self.assertIn("decoder", {row[1] for row in migrated.execute("pragma table_info(imports)")})
        p = self.root / "old.fit"
        p.write_bytes(fit())
        store.scan(self.c, self.root)
        with patch.object(store, "DECODER", reader.DECODER + 1):
            self.assertEqual(store.scan(self.c, self.root), 1)
        self.assertEqual(self.c.execute("SELECT count(*) FROM revisions").fetchone()[0], 2)
