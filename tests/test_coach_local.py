"""The worker socket uses the real API and local, isolated Chronicle state."""

import datetime as dt
import json
import os
import socket
import sys
import tempfile
import threading
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import yaml

from chronicle.config import Settings
from chronicle.storage import list_plan_sessions
from coach_service.local_api import LocalServer, _dispatch, start_local_api
from coach_service.store import compact


def frame(action="query", params=None):
    args = {"op": "capabilities"} if params is None else params
    return (
        compact(
            dict(
                jsonrpc="2.0",
                method="chronicle." + action,
                id="sentinel-local-api-ab12ef01",
                params=args,
            )
        )
        + "\n"
    ).encode()


class Local(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        env = patch.dict(
            os.environ,
            STATE_DIR=temp.name,
            ENABLE_COACH="true",
            ENABLE_AGENT_CONTROL_API="false",
            SETUP_ENV_FILE=str(self.home / "missing"),
            ENABLE_COACH_GARMIN_SYNC="false",
            COACH_SENTINEL_UID="",
            ENABLE_GARMIN="false",
            TIMEZONE="America/New_York",
        )
        env.start()
        self.addCleanup(env.stop)
        self.settings = Settings.from_env()
        self.day = str(dt.date.today() + dt.timedelta(days=4))
        self.body = dict(
            date_local=self.day,
            planned_miles=4,
            workout={
                "label": "Mixed",
                "steps": [
                    {"type": "warmup", "duration": "10min"},
                    {
                        "repeat": 2,
                        "steps": [
                            {"type": "run", "duration": "400m", "target": "P($strength)"},
                            {"type": "recovery", "duration": "60s", "target": "H(z2)"},
                            {"type": "run", "duration": "200m"},
                        ],
                    },
                    {"type": "cooldown", "duration": "5min"},
                ],
            },
        )

    def call(self, action, params=None, *, writes=True):
        return _dispatch(self.settings, frame(action, params), writes=writes)

    def test_disabled_default_unprivileged_read_and_invalid_uid(self):
        self.assertIsNone(start_local_api(self.settings))
        for uid in ("0", "-1", "1000.1", "user"):
            with patch.dict(os.environ, COACH_SENTINEL_UID=uid):
                with self.assertRaises(ValueError):
                    start_local_api(self.settings)
        data = self.call("query", writes=False)["result"]["data"]
        self.assertEqual(data["actions"], ["query"])
        for action in (
            "preview",
            "status",
            "apply",
            "garmin",
            "shell",
            "edit",
            "query.extra",
            "query/../run",
        ):
            self.assertEqual(self.call(action, self.body, writes=False)["error"]["code"], -32601)
        self.assertFalse((self.home / "agent_control").exists())

    def test_bad_frame_and_user_input_redacted(self):
        for msg in (
            b"{}",
            b'{"id":"a","id":"b"}',
            b"[]",
            b"\xff",
            b"x" * 16385,
            frame().replace(b'"2.0"', b'"1.0"'),
            frame().replace(b'"params"', b'"url"'),
            frame(params={"op": "samples", "cols": ["position"]}),
            frame(params={"op": "week", "path": "private"}),
            frame(params={"op": "compare", "queries": [{"op": "compare", "queries": []}]}),
            frame(params={"op": "week", "date": "private" * 1000}),
        ):
            r = _dispatch(self.settings, msg)
            self.assertIn("error", r)
            self.assertNotIn("private", str(r))

    def test_grouped_steps_confirmation_readback_and_delivery_gate(self):
        paces = self.call("query", {"op": "paces"})["result"]["data"]
        self.assertFalse(paces["configured"])
        self.assertIn("P($strength)", paces["targets"])
        eq = self.call("query", {"op": "equivalent", "distance": "1mi", "race_time": "4:59"})["result"][
            "data"
        ]
        self.assertEqual(eq["input"]["time"], "4:59")
        result = self.call("preview", self.body)["result"]
        self.assertEqual(result["preview"]["garmin_steps"], 8)
        self.assertEqual(result["preview"]["resolved_targets"]["H(z2)"], "HR Z2")
        ack = {k: result[k] for k in ("draft_id", "version")}
        self.assertIn("error", self.call("apply", ack))
        self.assertIn("error", self.call("apply", {**ack, "confirmed": False}))
        ack["confirmed"] = True
        self.assertIn("error", self.call("garmin", ack))
        for _ in range(2):
            receipt = self.call("apply", ack)["result"]
            self.assertEqual(receipt["status"], "applied")
        rows = list_plan_sessions(
            self.settings.processed_log_file, start_date=self.day, end_date=self.day
        )
        self.assertEqual(len(rows[self.day]), 1)
        detail = self.call("query", {"op": "workouts", "workout_code": receipt["workout_code"]})[
            "result"
        ]["data"]
        self.assertEqual(detail["steps"], result["preview"]["steps"])
        self.assertIn("disabled", self.call("garmin", ack)["error"]["message"])
        status = self.call("status", {"draft_id": ack["draft_id"]})["result"]
        self.assertEqual(status["garmin"], "not_requested")

    def test_calendar_prescriptions(self):
        template = dict(type="structured_run",label="Cruise",refs={"pace:MP":420},
            steps=[dict(type="warmup",duration="1mi"),dict(repeat=8,between_only=True,
            steps=[dict(type="run",duration="800m",target="pace:$MP+15"),
                   dict(type="recovery",duration="400m")]),dict(type="cooldown",duration="remaining")])
        dates=[str(dt.date.fromisoformat(self.day)+dt.timedelta(days=i)) for i in range(42)]
        body=dict(templates=[template],calendar=[[d,0,9] if i%7 else [d] for i,d in enumerate(dates)])
        result=self.call("preview",body)["result"]
        ack=dict(draft_id=result["draft_id"],version=result["version"],confirmed=True)
        for _ in range(2):
            rows=self.call("apply",ack)["result"]["sessions"]
            self.assertEqual(len(rows),36)
            self.assertTrue(all(r[1]=="applied" for r in rows))
        self.assertEqual(self.call("status",dict(draft_id=ack["draft_id"]))["result"]["sessions"],rows)

    def test_named_methods_and_mount(self):
        base = Path(__file__).resolve().parents[1] / "deploy"
        doc = yaml.safe_load((base / "sentinelx/config.yaml").read_text())
        self.assertFalse(doc["allowed_commands"])
        self.assertTrue(
            {"exec", "script_run", "service", "read", "list", "edit", "git", "restart", "read_audit"}
            <= set(doc["disabled_ops"])
        )
        self.assertEqual(list(doc["local_apis"]), ["chronicle"])
        endpoint = doc["local_apis"]["chronicle"]
        self.assertEqual((endpoint["protocol"], endpoint["transport"]), ("jsonrpc", "unix"))
        self.assertEqual(
            {k: v["method"] for k, v in endpoint["actions"].items()},
            {k: "chronicle." + k for k in ("query", "preview", "status", "apply", "garmin")},
        )
        from coach_service.mcp import schemas
        for name,schema in schemas().items():
            if name!="query":
                self.assertEqual(endpoint["actions"][name]["params"],schema)
        examples=self.call("query",{"op":"capabilities","topic":"workouts"})["result"]["data"]["preview_examples"]
        for name in ("single","bulk"):
            self.assertEqual(self.call("preview",examples[name])["result"]["status"],"preview")
        overlay = yaml.safe_load((base / "dockge/sentinel.optional.yaml").read_text())["services"]
        self.assertEqual(list(overlay), ["chronicle-worker"])
        worker = overlay["chronicle-worker"]
        self.assertEqual(set(worker), {"volumes", "environment"})
        self.assertEqual(len(worker["volumes"]), 1)
        bind = worker["volumes"][0]
        self.assertEqual(bind["source"] + "/coach.sock", endpoint["path"])
        self.assertEqual(bind["target"], "/run/chronicle-coach")
        self.assertFalse(bind["bind"]["create_host_path"])

    @contextmanager
    def running(self, uid):
        with LocalServer(self.settings, uid, self.home / "coach.sock") as server:
            t = threading.Thread(
                target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
            )
            t.start()
            try:
                yield server
            finally:
                server.shutdown()
                t.join(2)

    def connect(self, payload):
        with socket.socket(socket.AF_UNIX) as client:
            client.settimeout(4)
            client.connect(str(self.home / "coach.sock"))
            try:
                client.sendall(payload)
                client.shutdown(socket.SHUT_WR)
                with client.makefile("rb") as f:
                    return f.readline(8192)
            except (ConnectionResetError, BrokenPipeError):
                return b""

    @unittest.skipUnless(sys.platform == "linux", "Linux peer credentials")
    def test_socket_permissions_exclusivity_and_stale_recovery(self):
        path = self.home / "coach.sock"
        uid = os.getuid() or 1000
        path.write_text("unrelated")
        with self.assertRaises(FileExistsError):
            LocalServer(self.settings, uid, path)
        self.assertEqual(path.read_text(), "unrelated")
        path.unlink()
        path.symlink_to(self.home / "other")
        with self.assertRaises(FileExistsError):
            LocalServer(self.settings, uid, path)
        path.unlink()
        self.home.chmod(0o777)
        with self.assertRaises(PermissionError):
            LocalServer(self.settings, uid, path)
        self.home.chmod(0o700)
        with socket.socket(socket.AF_UNIX) as abandoned:
            abandoned.bind(str(path))
        with self.running(uid + 1):
            self.assertEqual(path.stat().st_mode & 0o777, 0o660)
            with self.assertRaises(BlockingIOError):
                LocalServer(self.settings, uid, path)
            self.assertEqual(self.connect(frame()), b"")
        self.assertFalse(path.exists())

    @unittest.skipUnless(
        sys.platform == "linux" and getattr(os, "getuid", lambda: 0)(), "Run as Linux nonroot"
    )
    def test_real_peer_only_one_request_per_connection(self):
        with self.running(os.getuid()):
            reply = json.loads(self.connect(frame()))
            self.assertEqual(reply["result"]["data"]["actions"], ["query"])
            self.assertEqual(reply["id"], "sentinel-local-api-ab12ef01")
            for msg in (b"{}\n", frame().strip(), b" \n", frame("preview", self.body)):
                self.assertIn("error", json.loads(self.connect(msg)))
            self.assertFalse((self.home / "agent_control").exists())
