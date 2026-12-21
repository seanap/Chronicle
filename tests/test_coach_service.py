"""Exercise the real Flask routes, with disposable storage and no network."""

import datetime as dt
import json
import os
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

from chronicle import api_server, coach_actions, storage
from coach_service.store import db, scan
from tests.coach_support import fit


class CoachAPI(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.inbox = self.root / "coach" / "inbox"
        self.inbox.mkdir(parents=True)
        env = patch.dict(
            os.environ,
            STATE_DIR=tmp.name,
            TIMEZONE="America/New_York",
            ENABLE_COACH="true",
            ENABLE_AGENT_CONTROL_API="true",
            AGENT_CONTROL_READ_API_KEY="fixture-read",
            AGENT_CONTROL_WRITE_API_KEY="fixture-write",
            ENABLE_GARMIN="true",
            ENABLE_COACH_GARMIN_SYNC="true",
            SETUP_ENV_FILE=str(self.root / ".env"),
        )
        env.start()
        self.addCleanup(env.stop)
        self.settings = api_server.Settings.from_env()
        self.path = self.settings.processed_log_file
        self.client = api_server.app.test_client()
        self.day = str(dt.date.today() + dt.timedelta(days=5))
        self.proposal = dict(
            date_local=self.day,
            planned_miles=5,
            workout={
                "label": "Intervals",
                "steps": [
                    {"type": "warmup", "duration": "10min"},
                    {
                        "type": "run",
                        "duration": "400m",
                        "target": "H(z2)",
                        "repeat": 4,
                        "recovery": "60s",
                    },
                    {"type": "cooldown", "duration": "1mi"},
                ],
            },
        )

    def send(self, action, body, key="fixture-read", **opts):
        return self.client.post(
            "/agent-control/coach/" + action, json=body, headers={"X-Chronicle-Agent-Key": key}, **opts
        )

    def ask(self, **q):
        res = self.send("query", q)
        self.assertEqual(res.status_code, 200, res.data)
        self.assertLessEqual(len(res.data), 8192)
        self.assertEqual(res.headers.get("Cache-Control"), "no-store")
        return res.get_json()["data"]

    def index(self):
        (self.inbox / "a.fit").write_bytes(fit(gps=True))
        with closing(db(self.root / "coach" / "coach.db")) as c:
            scan(c, self.inbox)

    def preview(self):
        res = self.send("preview", self.proposal)
        self.assertEqual(res.status_code, 201, res.data)
        body = res.get_json()
        return {"confirmed": True, "version": body["version"], "draft_id": body["draft_id"]}

    def apply(self):
        ack = self.preview()
        result = self.send("apply", ack, "fixture-write")
        self.assertEqual(result.status_code, 200, result.data)
        return ack

    def enqueue(self):
        ack = self.apply()
        self.assertEqual(self.send("garmin", ack, "fixture-write").status_code, 202)
        return ack

    def status(self, ack):
        return self.send("status", {"draft_id": ack["draft_id"]}).get_json()["garmin"]

    def test_disabled_and_keyless_fail_even_via_local_proxy(self):
        for setting in ("ENABLE_COACH", "ENABLE_AGENT_CONTROL_API"):
            with patch.dict(os.environ, {setting: "false"}):
                self.assertEqual(self.send("query", {"op": "recent"}).status_code, 404)
        self.assertEqual(self.send("query", {"op": "week"}, "wrong").status_code, 401)
        with patch.dict(os.environ, AGENT_CONTROL_READ_API_KEY="", AGENT_CONTROL_WRITE_API_KEY=""):
            self.assertEqual(self.send("query", {"op": "week"}).status_code, 503)
        with patch.dict(os.environ, AGENT_CONTROL_WRITE_API_KEY="fixture-read"):
            self.assertEqual(self.send("apply", {}).status_code, 403)

    def test_load_reports_only_real_paired_plan_days(self):
        storage.upsert_plan_day(
            self.path, date_local="2025-01-15", planned_total_miles=4, actual_total_miles=5
        )
        storage.upsert_plan_day(self.path, date_local="2025-01-14", planned_total_miles=3)
        one = self.ask(op="load", date="2025-01-15")["periods"][0]
        self.assertEqual(
            one["plan"],
            dict(
                planned_mi=7,
                actual_mi=5,
                planned_days=2,
                actual_days=1,
                paired_days=1,
                paired_delta_mi=1,
            ),
        )
        self.assertIsNone(one["totals"]["m"])

    def test_request_boundaries(self):
        url = "/agent-control/coach/query"
        headers = {"X-Chronicle-Agent-Key": "fixture-read"}
        for raw, status in [
            (b"{}", 400),
            (b'{"op":"week","op":"week"}', 400),
            (b'{"op":"week","days":NaN}', 400),
            (b"x" * 4097, 413),
            (b"\xff", 400),
            (b"[]", 400),
        ]:
            self.assertEqual(
                self.client.post(
                    url, data=raw, headers=headers, content_type="application/json"
                ).status_code,
                status,
            )
        self.assertEqual(self.client.post(url, headers=headers, data="hello").status_code, 415)
        for q in (
            {"op": "capabilities", "url": "invalid"},
            {"op": "compare", "queries": [{"op": "compare"}]},
            {"op": "samples", "cols": ["position"]},
            {"op": "week", "days": True},
            {"op": "apply"},
            {"op": "week", "date": "20250115"},
            {"op": "week", "date": "2025-02-30"},
        ):
            self.index()
            self.assertEqual(self.send("query", q).status_code, 400, q)

    def test_existing_day_only_mileage_survives_in_actual_plan_ui(self):
        from chronicle.plan_data import get_plan_payload

        storage.upsert_plan_day(
            self.path, date_local=self.day, planned_total_miles=3, run_type="Easy", notes="preserve"
        )
        draft = self.send("preview", self.proposal).get_json()
        self.assertEqual(draft["preview"]["preserved_day_only_miles"], 3)
        self.assertEqual(draft["preview"]["new_total_miles"], 8)
        ack = {"confirmed": True, "draft_id": draft["draft_id"], "version": draft["version"]}
        for _ in range(2):
            self.assertEqual(self.send("apply", ack, "fixture-write").status_code, 200)
        ui = get_plan_payload(
            self.settings, start_date=self.day, end_date=self.day, dashboard_payload={}
        )
        day = next(row for row in ui["rows"] if row["date"] == self.day)
        self.assertEqual(day["planned_miles"], 8)
        self.assertEqual(day["planned_sessions"], [3, 5])
        self.assertEqual(day["notes"], "preserve")
        self.assertEqual(day["planned_sessions_detail"][0]["run_type"], "Easy")
        self.assertEqual(
            day["planned_sessions_detail"][1]["workout_code"], draft["preview"]["workout_code"]
        )

    def test_plan_joins_dashboard_actuals_once_and_uses_the_ui_session_total(self):
        date = "2025-01-15"
        storage.upsert_plan_day(self.path, date_local=date, planned_total_miles=12, actual_total_miles=8)
        storage.replace_plan_sessions_for_day(
            self.path, date_local=date, sessions=[{"planned_miles": 3}]
        )
        (self.root / "dashboard_data.json").write_text(
            json.dumps(
                {
                    "activities": [
                        {"date": date, "type": "Run", "distance": 3218.688},
                        {"date": date, "type": "Run", "distance": 3218.688},
                        {"date": date, "type": "Ride", "distance": 30000},
                    ]
                }
            )
        )
        day = self.ask(op="plan", date=date, days=1)["days"][0]
        self.assertEqual(day["planned_total_miles"], 3)
        self.assertEqual(day["actual_source"], "dashboard")
        self.assertAlmostEqual(day["actual_total_miles"], 4, places=3)
        paired = self.ask(op="load", date=date)["periods"][0]["plan"]
        self.assertEqual(paired["paired_delta_mi"], 1)
        self.assertEqual(paired["actual_days"], 1)

    def test_dashboard_without_fit_uses_only_cache(self):
        (self.root / "dashboard_data.json").write_text(
            json.dumps(
                {
                    "generated_at": "2025-01-16T00:00:00Z",
                    "activities": [
                        {
                            "name": "do-not-return",
                            "url": "hidden",
                            "date": "2025-01-15",
                            "type": "Run",
                            "start_date_local": "2025-01-15T10:00:00Z",
                            "moving_time": 400,
                            "distance": 2000,
                            "elevation_gain": 80,
                        },
                        {"date": "2025-01-14", "raw_type": "WeightTraining", "moving_time": 600},
                    ],
                }
            )
        )
        with patch(
            "chronicle.dashboard_data.get_dashboard_payload", side_effect=AssertionError("network")
        ):
            cached = self.ask(op="dashboard", date="2025-01-15")
            self.assertEqual(cached["sports"]["running"]["m"], 2000)
            self.assertNotIn("do-not-return", str(cached))
            self.assertEqual(self.ask(op="load", date="2025-01-15")["periods"][0]["strength_min"], 10)
            self.assertIsNone(self.ask(op="week", date="2025-01-15")["m"])
            self.assertFalse((self.root / "coach" / "coach.db").exists())
            self.index()
            coverage = self.ask(op="coverage", since="2025-01-01", date="2025-01-16")
            self.assertEqual(coverage["dashboard"]["matched"], 1)
            self.assertNotEqual(coverage["coverage"], "complete")

    def test_library_and_cached_training_are_read_only_projections(self):
        before = {f for f in self.root.rglob("*.yaml")}
        self.assertEqual(self.ask(op="workouts")["workouts"], [])
        self.assertEqual({f for f in self.root.rglob("*.yaml")}, before)
        self.assertEqual(self.ask(op="training")["available"], 0)
        self.settings.latest_json_file.write_text(
            json.dumps(
                {
                    "description": "private",
                    "activity_id": 999,
                    "updated_at_utc": "2025-01-16T12:00:00Z",
                    "template_context": {
                        "training": {
                            "resting_hr": 48,
                            "sleep_score": 82,
                            "acute_load": "N/A",
                            "readiness_feedback": "private",
                        },
                        "garmin": {"name": "private"},
                    },
                }
            )
        )
        latest = self.ask(op="training")
        self.assertEqual(latest["available"], 2)
        self.assertEqual(latest["metrics"]["resting_hr"], 48)
        self.assertNotIn("private", str(latest))
        self.assertNotIn("999", str(latest))
        self.apply()
        library = self.ask(op="workouts", limit=20)
        entry = next(w for w in library["workouts"] if w["label"] == "Intervals")
        self.assertEqual(set(entry), {"label", "code"})
        another = str(dt.date.today() + dt.timedelta(days=10))
        self.assertEqual(
            self.send(
                "preview", dict(workout_code=entry["code"], date_local=another, planned_miles=5)
            ).status_code,
            201,
        )

    def test_full_query_path_does_not_return_private_fields(self):
        self.index()
        for op in (
            "fields",
            "window",
            "curve",
            "mile",
            "hills",
            "reps",
            "laps",
            "history",
            "load",
            "fitness",
            "recent",
        ):
            data = self.ask(op=op, date="2025-01-15")
            for field in ('"position"', '"serial"', '"device"', '"coordinates"', '"source_device"'):
                self.assertNotIn(field, json.dumps(data))
        self.assertAlmostEqual(self.ask(op="mile")["result"]["mile_s"], 321.87)
        self.assertEqual(self.ask(op="samples", a=100, b=103)["result"][1][0], 100)
        self.assertIn("error", self.ask(op="window", date="2025-01-14"))
        self.assertEqual(self.ask(op="week", date="2025-01-15", calendar=True)["range"][0], "2025-01-13")

    def test_preview_requires_fresh_confirmation_and_preserves_existing_sessions(self):
        storage.upsert_plan_day(
            self.path,
            date_local=self.day,
            notes="private note",
            planned_total_miles=3,
            actual_total_miles=3,
        )
        storage.replace_plan_sessions_for_day(
            self.path,
            date_local=self.day,
            sessions=[
                {
                    "planned_miles": 3,
                    "actual_miles": 3,
                    "source_activity_id": "private-id",
                    "run_type": "E",
                }
            ],
        )

        def sessions():
            return storage.list_plan_sessions(self.path, start_date=self.day, end_date=self.day)[
                self.day
            ]

        before = sessions()
        ack = self.preview()
        self.assertEqual(sessions(), before)
        self.assertEqual(self.send("apply", ack).status_code, 401)
        for override, status in (
            ({"confirmed": False}, 400),
            ({"confirmed": "true"}, 400),
            ({"version": "stale"}, 409),
        ):
            self.assertEqual(
                self.send("apply", {**ack, **override}, "fixture-write").status_code, status
            )
        for _ in range(2):
            self.assertEqual(self.send("apply", ack, "fixture-write").status_code, 200)
        self.assertEqual(len(sessions()), 2)
        self.assertEqual(sessions()[0], before[0])
        self.assertEqual(storage.get_plan_day(self.path, date_local=self.day)["notes"], "private note")
        self.assertEqual(self.status(ack), "not_requested")
        day = self.ask(op="plan", date=self.day)
        self.assertEqual(day["days"][0]["planned_total_miles"], 8)
        self.assertNotIn("private", str(day))
        self.assertEqual(self.send("preview", self.proposal).status_code, 409)

    def test_stale_or_expired_preview_never_writes_workout(self):
        ack = self.preview()
        storage.upsert_plan_day(self.path, date_local=self.day, planned_total_miles=7)
        self.assertEqual(self.send("apply", ack, "fixture-write").status_code, 409)
        self.assertFalse(list(self.root.rglob("coach-*.yaml")))
        ack = self.preview()
        with patch("chronicle.coach_actions.time.time", return_value=4_000_000_000):
            self.assertEqual(self.send("apply", ack, "fixture-write").status_code, 409)

    def test_only_supported_structured_workouts(self):
        for changed in (
            {"planned_miles": True},
            {"planned_miles": -1},
            {"workout_code": "../outside"},
            {"workout": {"label": "bad", "steps": [{"type": "run", "duration": "1E"}]}},
            {"workout": {"label": "bad", "steps": [{"type": "run", "duration": "1mi", "repeat": 31}]}},
            {"workout": {"label": "bad", "steps": [{"type": "swim", "duration": "1mi"}]}},
            {
                "workout": {
                    "label": "bad",
                    "steps": [{"type": "run", "duration": "1mi", "target": "untrusted"}],
                }
            },
        ):
            self.assertEqual(
                self.send("preview", {**self.proposal, **changed}).status_code, 400, changed
            )
        self.assertFalse(storage.get_plan_day(self.path, date_local=self.day))

    def test_garmin_needs_separate_approval_and_matching_calendar(self):
        ack = self.preview()
        self.assertEqual(self.send("garmin", ack, "fixture-write").status_code, 409)
        self.assertEqual(self.send("apply", ack, "fixture-write").status_code, 200)
        self.assertEqual(self.send("garmin", ack).status_code, 401)
        with patch.dict(os.environ, ENABLE_COACH_GARMIN_SYNC="false"):
            self.assertEqual(self.send("garmin", ack, "fixture-write").status_code, 403)
        self.assertEqual(self.send("garmin", ack, "fixture-write").status_code, 202)
        self.assertEqual(self.send("garmin", ack, "fixture-write").status_code, 200)
        remote = Mock()
        remote.upload_workout.return_value = {"workoutId": 850}
        remote.get_scheduled_workouts.side_effect = [
            {"calendarItems": [{"date": "2001-01-01", "workoutId": 850}]},
            {"calendarItems": [{"date": self.day, "workoutId": 850}]},
        ]
        for status in ("verifying", "verified", "verified"):
            coach_actions.process_pending(self.settings, lambda: remote)
            self.assertEqual(self.status(ack), status)
        remote.upload_workout.assert_called_once()
        remote.schedule_workout.assert_called_once_with(850, self.day)
        dto = remote.upload_workout.call_args.args[0]
        steps = dto["workoutSegments"][0]["workoutSteps"]
        self.assertEqual(len(steps), 10)
        self.assertEqual(steps[0]["endConditionValue"], 600)
        self.assertEqual(steps[1]["zoneNumber"], 2)
        self.assertEqual(steps[-1]["endConditionValue"], 1609.344)
        self.assertNotIn("notes", str(dto))
        self.assertEqual(self.send("garmin", ack, "fixture-write").get_json()["garmin"], "verified")

    def test_calendar_delivery_conflict_and_resume(self):
        tomorrow=str(dt.date.fromisoformat(self.day)+dt.timedelta(days=1))
        template=dict(type="structured_run",label="Hill",steps=[
            dict(type="warmup",duration="1mi"),
            dict(repeat=10,steps=[dict(type="run",duration="20s",instructions="5K effort"),
                                  dict(type="recovery",duration="lap")])])
        self.proposal=dict(templates=[template],calendar=[[self.day,0,8],[tomorrow,0,8]])
        ack=self.apply()
        for _ in range(2):
            self.assertEqual(self.send("garmin",ack,"fixture-write").status_code,200)
        remote=Mock()
        remote.upload_workout.return_value={"workoutId":855}
        remote.get_scheduled_workouts.side_effect=[
            {"calendarItems":[dict(date=self.day,itemType="workout")]},
            {"calendarItems":[]},
            {"calendarItems":[dict(date=tomorrow,workoutId=855)]}]
        for _ in range(3):
            coach_actions.process_pending(self.settings,lambda:remote)
        remote.upload_workout.assert_called_once()
        remote.schedule_workout.assert_called_once_with(855,tomorrow)
        steps=remote.upload_workout.call_args.args[0]["workoutSegments"][0]["workoutSteps"]
        self.assertEqual(steps[0]["endCondition"]["conditionTypeId"],3)
        self.assertEqual(steps[1]["workoutSteps"][1]["endCondition"]["conditionTypeId"],1)
        rows=self.send("status",{"draft_id":ack["draft_id"]}).get_json()["sessions"]
        self.assertEqual([r[2] for r in rows],["needs_review","verified"])

    def test_explicit_marathon_goal(self):
        self.proposal["workout"] = dict(type="structured_run", label="MP",
            refs={"pace:configuredMP": "goal"},
            steps=[dict(type="run", duration="remaining", target="pace:$configuredMP")])
        self.assertEqual(self.send("preview", self.proposal).status_code, 400)
        storage.set_plan_setting(self.path, "pace_workshop.marathon_goal", "3:30:00")
        ack = self.preview()
        storage.set_plan_setting(self.path, "pace_workshop.marathon_goal", "3:31:00")
        self.assertEqual(self.send("apply", ack, "fixture-write").status_code, 409)

    def test_discovered_future_lifecycle(self):
        examples = self.ask(op="capabilities", topic="workouts")["preview_examples"]
        self.proposal = examples["bulk"]
        self.apply()
        date = self.proposal["calendar"][0][0]
        for example in ("replace", "move", "cancel"):
            session = self.ask(op="plan", date=date, days=1)["days"][0]["sessions"][0]
            self.proposal = dict(
                examples[example],
                date_local=date,
                ordinal=session["ordinal"],
                workout_code=session["workout_code"],
            )
            ack = self.apply()
            self.assertTrue(
                self.send("apply", ack, "fixture-write").get_json()["plan_changed"]
            )
            date = self.proposal.get("to_date", date)
        self.assertFalse(
            storage.list_plan_sessions(self.path, start_date=date, end_date=date).get(
                date
            )
        )

    def test_managed_garmin_lifecycle(self):
        ack = self.enqueue()
        remote = Mock()
        entries = []

        def schedule(wid, date):
            entries.append(
                dict(date=date, id=wid + 100, workoutId=wid, itemType="workout")
            )

        def detail(sid):
            item = next(x for x in entries if x["id"] == sid)
            return dict(
                calendarDate=item["date"], workout=dict(workoutId=item["workoutId"])
            )

        def move(sid, date):
            next(x for x in entries if x["id"] == sid)["date"] = date
            raise TimeoutError()

        def remove(sid):
            entries.remove(next(x for x in entries if x["id"] == sid))

        remote.upload_workout.side_effect = [dict(workoutId=11), dict(workoutId=12)]
        remote.schedule_workout.side_effect = schedule
        remote.get_scheduled_workouts.side_effect = lambda *args: dict(
            calendarItems=entries
        )
        remote.get_scheduled_workout_by_id.side_effect = detail
        remote.reschedule_workout.side_effect = move
        remote.unschedule_workout.side_effect = remove

        def tick():
            coach_actions.process_pending(self.settings, lambda: remote)

        tick()
        self.assertEqual(self.status(ack), "verified")
        date = self.day
        tomorrow = str(dt.date.fromisoformat(date) + dt.timedelta(days=1))
        schedule(44, date)
        for op, fields in [
            ("reschedule", dict(to_date=tomorrow)),
            (
                "modify",
                dict(
                    replacement=dict(
                        planned_miles=4,
                        workout=dict(
                            type="structured_run",
                            label="New",
                            steps=[dict(type="run", duration="remaining")],
                        ),
                    )
                ),
            ),
            ("delete", {}),
        ]:
            session = storage.list_plan_sessions(
                self.path, start_date=date, end_date=date
            )[date][0]
            self.proposal = dict(
                date_local=date,
                ordinal=session["ordinal"],
                workout_code=session["workout_code"],
                change=op,
                **fields,
            )
            ack = self.preview()
            self.assertEqual(self.send("garmin", ack, "fixture-write").status_code, 409)
            self.assertFalse(
                self.send("apply", ack, "fixture-write").get_json()["plan_changed"]
            )
            self.assertEqual(self.send("garmin", ack, "fixture-write").status_code, 202)
            tick()
            self.assertEqual(self.status(ack), "verified")
            self.assertTrue(
                self.send("garmin", ack, "fixture-write").get_json()["plan_changed"]
            )
            tick()
            date = tomorrow
        self.assertEqual([x["workoutId"] for x in entries], [44])
        remote.reschedule_workout.assert_called_once_with(111, tomorrow)
        self.assertEqual(remote.unschedule_workout.call_count, 2)
        remote.delete_workout.assert_not_called()

    def test_changed_or_completed_session_rejected(self):
        ack = self.apply()
        session = storage.list_plan_sessions(
            self.path, start_date=self.day, end_date=self.day
        )[self.day][0]
        self.proposal = dict(
            date_local=self.day,
            ordinal=session["ordinal"],
            workout_code=session["workout_code"],
            change="cancel",
        )
        edit = self.preview()
        with storage._connect_runtime_db(self.path) as conn:
            conn.execute("UPDATE plan_sessions SET actual_miles=2")
        self.assertEqual(self.send("apply", edit, "fixture-write").status_code, 409)
        self.assertEqual(self.send("preview", self.proposal).status_code, 409)
        self.assertEqual(self.send("garmin", ack, "fixture-write").status_code, 409)

    def test_changed_schedule_identity_blocks_delete_and_allows_fresh_preview(self):
        original = self.enqueue()
        remote = Mock()
        item = dict(date=self.day, id=14, workoutId=9)
        remote.upload_workout.return_value = dict(workoutId=9)
        remote.get_scheduled_workouts.return_value = dict(calendarItems=[item])
        remote.get_scheduled_workout_by_id.return_value = dict(
            calendarDate=self.day, workout=dict(workoutId=9)
        )
        coach_actions.process_pending(self.settings, lambda: remote)
        self.assertEqual(self.status(original), "verified")
        row = storage.list_plan_sessions(
            self.path, start_date=self.day, end_date=self.day
        )[self.day][0]
        self.proposal = dict(
            change="delete",
            date_local=self.day,
            ordinal=row["ordinal"],
            workout_code=row["workout_code"],
        )
        edit = self.enqueue()
        item["id"] = 15
        coach_actions.process_pending(self.settings, lambda: remote)
        self.assertEqual(self.status(edit), "needs_review")
        remote.unschedule_workout.assert_not_called()
        self.preview()

    def test_no_repost_on_uncertain_garmin_outcome(self):
        ack = self.enqueue()
        remote = Mock()
        remote.upload_workout.return_value = {"workoutId": 851}
        remote.schedule_workout.side_effect = TimeoutError()
        remote.get_scheduled_workouts.return_value = {"calendarItems": []}
        for _ in range(5):
            coach_actions.process_pending(self.settings, lambda: remote)
        self.assertEqual(self.status(ack), "needs_review")
        remote.upload_workout.assert_called_once()
        remote.schedule_workout.assert_called_once()
        self.assertEqual(remote.get_scheduled_workouts.call_count, 3)

    def test_cancel_when_plan_changes_before_delivery(self):
        ack = self.enqueue()
        storage.replace_plan_sessions_for_day(self.path, date_local=self.day, sessions=[])
        client = Mock()
        coach_actions.process_pending(self.settings, client)
        client.assert_not_called()
        self.assertEqual(self.status(ack), "needs_review")
