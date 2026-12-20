"""Exercise HTTP request shapes with a fake Drive session and real SQLite files."""

import datetime as dt
import io
import json
import sqlite3
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

from coach_service import bridge, store
from tests.coach_support import fit

IDS = {key: "id_" + key.replace(" ", "_") for key in ("folder",) + bridge.SLOTS}


class Response:
    def __init__(self, body):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def json(self):
        return self.body

    def raise_for_status(self):
        pass

    def iter_content(self, size):
        for i in range(0, len(self.body), size):
            yield self.body[i : i + size]


class Drive:
    def __init__(self):
        self.meta = {
            file_id: dict(
                id=file_id,
                ownedByMe=True,
                shared=False,
                trashed=False,
                parents=[IDS["folder"]],
                mimeType=bridge.FOLDER if name == "folder" else "text/plain",
                capabilities={"canEdit": True},
                modifiedTime=dt.datetime.now(dt.timezone.utc).isoformat(),
            )
            for name, file_id in IDS.items()
        }
        self.body = {file_id: b"" for file_id in IDS.values()}
        self.reads = []
        self.writes = []
        self.down = None
        self.credentials = Mock()
        self.credentials.to_json.return_value = '{"fixture":"fake"}'

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def get(self, url, params, timeout, stream=False):
        key = url.removeprefix(bridge.BASE + "/")
        self.reads.append(key)
        if self.down == key and stream:
            raise PermissionError("do not print this body")
        if stream:
            assert params == {"alt": "media"}
            return Response(self.body[key])
        assert "ownedByMe" in params["fields"]
        return Response(self.meta[key])

    def patch(self, url, params, headers, data, timeout):
        key = url.removeprefix(bridge.UPLOAD + "/")
        assert key in [IDS[x] for x in ("Now", "Answer", "Pip Answer")]
        assert headers["Content-Type"].startswith("text/plain")
        assert params == {"uploadType": "media"} and len(data) <= 8192
        self.writes.append(key)
        self.body[key] = data
        return Response({})

    def post(self, url, json, timeout):
        name = json["name"].removeprefix("Chronicle ").removesuffix(".txt")
        name = "folder" if name == "Coach" else name
        if name == self.down:
            raise TimeoutError()
        if name != "folder":
            assert json["parents"] == [IDS["folder"]]
        return Response({"id": IDS[name]})


class Transport(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.index = self.root / "coach.db"
        state = patch.multiple(bridge, INDEX=self.index, STATE=self.root)
        state.start()
        self.addCleanup(state.stop)
        self.db = store.db(self.index)
        self.addCleanup(self.db.close)
        self.conn = store.db(self.root / "mailbox.db")
        self.addCleanup(self.conn.close)
        self.drive = Drive()
        self.last = {}
        self.raw = b'{"op":"recent","rid":"sample-1"}'
        self.drive.body[IDS["Ask"]] = self.raw
        self.drive.body[IDS["Pip Ask"]] = self.raw.replace(b"sample-1", b"sample-2")

    def poll(self, sent=None):
        return bridge.poll(self.conn, self.drive, IDS, self.last, sent)

    def test_private_owner_and_permissions_fail_closed(self):
        for changed in (
            {"shared": True},
            {"ownedByMe": False},
            {"trashed": True},
            {"parents": ["other"]},
            {"capabilities": {"canEdit": False}},
            {"mimeType": "application/octet-stream"},
            {"modifiedTime": None},
            {"id": "unknown"},
        ):
            with patch.dict(self.drive.meta[IDS["Ask"]], changed), self.assertRaises(RuntimeError):
                self.poll()
        self.assertEqual(self.drive.writes, [])
        with self.assertRaises(ValueError):
            bridge.private(self.drive, {**IDS, "Ask": IDS["Answer"]})

    def test_concurrent_slots_only_two_idle_reads_and_immutable_replay(self):
        sent, active = self.poll()
        self.assertTrue(active)
        self.assertEqual(self.drive.writes, [IDS[x] for x in ("Now", "Answer", "Pip Answer")])
        original = self.drive.body[IDS["Answer"]]
        self.assertEqual(json.loads(original)["rid"], "sample-1")
        self.assertEqual(json.loads(self.drive.body[IDS["Pip Answer"]])["rid"], "sample-2")
        self.drive.reads.clear()
        self.assertEqual(self.poll(sent), (sent, False))
        self.assertEqual(self.drive.reads, [IDS["Ask"], IDS["Pip Ask"]])
        source = self.root / "one.fit"
        source.write_bytes(fit())
        store.ingest(self.db, source)
        self.last.clear()
        self.poll(sent)
        self.assertEqual(self.drive.body[IDS["Answer"]], original)
        self.assertEqual(self.drive.writes.count(IDS["Now"]), 2)
        with bridge.reading() as c, self.assertRaises(sqlite3.OperationalError):
            c.execute("DELETE FROM runs")

    def test_one_slot_fails_other_slot_fulfills_and_recovers(self):
        self.drive.down = IDS["Ask"]
        messages = io.StringIO()
        with redirect_stdout(messages), self.assertRaises(RuntimeError):
            self.poll()
        self.assertNotIn("do not print", messages.getvalue())
        self.assertIn(IDS["Pip Answer"], self.drive.writes)
        self.drive.down = None
        self.poll()
        self.assertEqual(self.drive.writes.count(IDS["Pip Answer"]), 1)
        self.assertIn(IDS["Answer"], self.drive.writes)

    def test_stale_expired_conflicting_and_oversize_requests(self):
        now = int(time.time())
        first = bridge.handle(self.conn, self.raw, index=self.db)
        self.assertIn("revision", first)
        self.assertIn(
            "ID already used", bridge.handle(self.conn, self.raw.replace(b"recent", b"week"))["error"]
        )
        with patch("coach_service.bridge.time.time", return_value=now + bridge.LIFETIME + 1):
            self.assertIn("expired", bridge.handle(self.conn, self.raw)["error"])
            self.assertEqual(self.conn.execute("SELECT count(*) FROM replies").fetchone()[0], 0)
        self.drive.meta[IDS["Ask"]]["modifiedTime"] = store.utc(now - 310)
        self.drive.body[IDS["Ask"]] = self.raw.replace(b"sample-1", b"sample-3")
        self.drive.body[IDS["Pip Ask"]] = b"secret" * 700
        self.poll()
        self.assertIn("stale", json.loads(self.drive.body[IDS["Answer"]])["error"])
        self.assertNotIn(b"secret", self.drive.body[IDS["Pip Answer"]])
        self.assertIn("error", json.loads(self.drive.body[IDS["Pip Answer"]]))

    def test_partial_setup_resumes_and_failed_reauthorization_preserves_token(self):
        self.drive.down = "Answer"
        with patch.object(bridge, "connect", return_value=self.drive), self.assertRaises(TimeoutError):
            bridge.setup()
        path = self.root / "ids.json"
        self.assertEqual(set(json.loads(path.read_text())), {"folder", "Ask"})
        self.drive.down = None
        with patch.object(bridge, "connect", return_value=self.drive), redirect_stdout(io.StringIO()):
            bridge.setup()
        self.assertEqual(json.loads(path.read_text()), IDS)
        token = self.root / "token.json"
        self.drive.meta[IDS["folder"]]["shared"] = True
        self.drive.credentials.to_json.return_value = "invalid"
        with (
            patch.object(bridge, "connect", return_value=self.drive),
            patch("sys.argv", ["bridge", "reauthorize"]),
            self.assertRaises(RuntimeError),
        ):
            bridge.main()
        self.assertEqual(json.loads(token.read_text()), {"fixture": "fake"})
