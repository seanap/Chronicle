"""Future Coach session edits. Never select a Garmin object by label or date alone."""

import datetime as dt
import json
import time
from zoneinfo import ZoneInfo

from . import agent_store, storage
from . import coach_actions as coach
from . import workout_workshop as workshop
from .coach_actions import Conflict, version


def future(settings, date):
    coach._validate_date(settings, date)
    if date <= dt.datetime.now(ZoneInfo(settings.timezone)).date().isoformat():
        raise Conflict("Only future sessions can be changed")


def snapshot(conn, settings, date):
    future(settings, date)
    day, rows, digest = coach._snapshot(conn, date)
    if (
        day.get("is_complete")
        or day.get("actual_total_miles") is not None
        or any(r["source_activity_id"] or r["actual_miles"] is not None for r in rows)
    ):
        raise Conflict("Day contains completed or linked activity")
    return day, rows, digest


def read_receipt(conn, key):
    row = conn.execute(
        "SELECT value_json FROM runtime_kv WHERE key=?", ("coach.delivery." + key,)
    ).fetchone()
    return json.loads(row[0]) if row else {}


def prepare(settings, request, actor):
    source = request["date_local"]
    op = request["change"]
    required = {"date_local", "ordinal", "change", "workout_code"}
    if op == "reschedule":
        required.add("to_date")
    elif op in ("modify", "replace"):
        required.add("replacement")
    elif op not in ("cancel", "delete"):
        raise Conflict("Use modify, replace, reschedule, cancel or delete")
    coach._keys(request, required)
    target = request.get("to_date", source)
    path = settings.processed_log_file
    with storage._connect_runtime_db(path) as conn:
        conn.execute("BEGIN")
        _day, rows, base = snapshot(conn, settings, source)
        matches = [
            r
            for r in rows
            if r["ordinal"] == request["ordinal"]
            and r["workout_code"] == request["workout_code"]
        ]
        if type(request["ordinal"]) != int or len(matches) != 1:
            raise Conflict(
                "Refresh plan and use its exact date, ordinal and workout_code"
            )
        row = matches[0]
        previous = next(
            (
                d
                for d in agent_store.list_drafts(
                    settings.state_dir, resource_kind="coach_session"
                )
                if "coach-" + version(d["draft_id"]) == row["session_id"]
                and d["status"] == "applied"
            ),
            None,
        )
        if not previous or not coach._attached(path, previous):
            raise Conflict("Only unchanged Coach-managed sessions are editable")
        old = previous["draft_id"]
        receipt = read_receipt(conn, old)
        if conn.execute(
            "SELECT 1 FROM runtime_kv WHERE key=?", ("coach.edit." + old,)
        ).fetchone():
            raise Conflict("Change in progress or unresolved. Check the change status.")
        if receipt and (
            receipt.get("status") != "verified" or not receipt.get("workout_id")
        ):
            raise Conflict("Prior delivery unresolved. Check status first")
        dest, others, dest_base = snapshot(conn, settings, target)
        if op == "reschedule" and (
            source == target
            or others
            or dest.get("planned_total_miles")
            or dest.get("run_type")
        ):
            raise Conflict("Choose a different empty future date")
    removing = op in ("cancel", "delete")
    spec = request.get(
        "replacement",
        {"workout_code": row["workout_code"], "planned_miles": row["planned_miles"]},
    )
    coach._keys(spec, {"planned_miles"}, {"workout", "workout_code"})
    if ("workout" in spec) == ("workout_code" in spec):
        raise ValueError()
    body = dict(spec, date_local=target)
    miles = 0 if removing else spec["planned_miles"]
    details = {}
    remote = None
    code = row["workout_code"]
    if not removing:
        body, workout, remote = coach._resolve(path, body)
        code = workout["workout_id"]
        if any(
            r["session_id"] != row["session_id"] and r["workout_code"] == code
            for r in others
        ):
            raise Conflict("Duplicate workout")
        details = coach.workout_details(path, workout, remote)
        if (
            op == "reschedule"
            and receipt
            and version(remote) != receipt.get("remote_hash")
        ):
            raise Conflict("Original definition changed. Use replace instead")
    change = {
        "op": op,
        "source": source,
        "old": old,
        "receipt": receipt,
        "session": row["session_id"],
        "bases": [base, dest_base],
    }
    body["_change"] = change
    preview = dict(
        date_local=target,
        timezone=settings.timezone,
        workout_code=code,
        add_miles=miles,
        change=op,
        original_date=source,
        original_code=row["workout_code"],
        original_miles=row["planned_miles"],
        ordinal=row["ordinal"],
        garmin_required=bool(receipt),
        effect="Remove scheduled occurrence only. Keep library and history."
        if removing
        else "Change one session only.",
        **details,
    )
    return coach._save_preview(
        settings, body, actor, version(change), remote, preview, code
    )


def validate(conn, settings, draft):
    body = draft["payload"]
    change = body["_change"]
    source = change["source"]
    target = body["date_local"]
    day, rows, base = snapshot(conn, settings, source)
    _, _, dest = snapshot(conn, settings, target)
    if [base, dest] != change["bases"] or read_receipt(conn, change["old"]) != change[
        "receipt"
    ]:
        raise Conflict("Plan or delivery changed. Preview again")
    pending = conn.execute(
        "SELECT value_json FROM runtime_kv WHERE key=?",
        ("coach.edit." + change["old"],),
    ).fetchone()
    if pending and json.loads(pending[0]) != draft["draft_id"]:
        raise Conflict("Another change is pending")
    return day, rows


def finish(settings, draft, receipt=None):
    path = settings.processed_log_file
    body = draft["payload"]
    change = body["_change"]
    p = draft["validation"]["preview"]
    date = p["date_local"]
    source = change["source"]
    now = dt.datetime.now(dt.UTC).isoformat()
    key = draft["draft_id"]
    with storage._connect_runtime_db(path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        day, rows = validate(conn, settings, draft)
        remaining = [r for r in rows if r["session_id"] != change["session"]]
        total = sum(r["planned_miles"] or 0 for r in remaining)
        if change["op"] in ("delete", "cancel"):
            conn.execute(
                "DELETE FROM plan_sessions WHERE session_id=?", (change["session"],)
            )
        else:
            kind = "Strength" if p.get("type") == "strength" else "SOS"
            if source != date:
                conn.execute(
                    """INSERT INTO plan_days(date_local,timezone,planned_total_miles,run_type,updated_at_utc)
                    VALUES(?,?,?,?,?) ON CONFLICT(date_local) DO UPDATE SET planned_total_miles=excluded.planned_total_miles,
                    run_type=excluded.run_type, updated_at_utc=excluded.updated_at_utc""",
                    (date, settings.timezone, p["add_miles"], kind, now),
                )
            else:
                total += p["add_miles"]
            conn.execute(
                """UPDATE plan_sessions SET session_id=?,date_local=?,planned_miles=?,workout_code=?,run_type=?,updated_at_utc=?
                WHERE session_id=?""",
                (
                    "coach-" + version(key),
                    date,
                    p["add_miles"],
                    p["workout_code"],
                    kind,
                    now,
                    change["session"],
                ),
            )
        run_type = day.get("run_type")
        if not remaining and run_type in ("SOS", "Strength"):
            run_type = (
                None if source != date or change["op"] in ("delete", "cancel") else kind
            )
        conn.execute(
            "UPDATE plan_days SET planned_total_miles=?,run_type=?,updated_at_utc=? WHERE date_local=?",
            (total, run_type, now, source),
        )

        def put(name, value):
            conn.execute(
                "INSERT OR REPLACE INTO runtime_kv(key,value_json,updated_at_utc) VALUES(?,?,?)",
                (name, json.dumps(value), now),
            )

        put("coach.edit." + change["old"], key)
        put("coach.finished." + key, True)
        if receipt is not None:
            put("coach.delivery." + key, dict(receipt, status="verified"))


def action(settings, op, body, actor, draft):
    path = settings.processed_log_file
    key = draft["draft_id"]
    info = draft["validation"]
    payload = draft["payload"]
    change = payload["_change"]

    def status():
        result = coach._receipt(settings, coach._get(settings, key))
        result["plan_changed"] = bool(
            storage.get_runtime_value(path, "coach.finished." + key)
        )
        result["garmin_required"] = bool(change["receipt"])
        if result["garmin"] == "needs_review":
            stored = storage.get_runtime_value(path, "coach.delivery." + key, {})
            result["next_step"] = (
                "No write attempted. Refresh plan and preview again."
                if stored.get("no_write")
                else "Uncertain delivery. Check Garmin before any replacement."
            )
        return result

    if op == "status":
        coach._keys(body, {"draft_id"})
        return status(), 200
    coach._keys(body, {"draft_id", "version", "confirmed"}, {"authorization"})
    if body["confirmed"] is not True or body.get("authorization", "followup") not in (
        "followup",
        "original_request",
    ):
        raise ValueError()
    with coach._lock(path):
        draft = coach._get(settings, key)
        if (
            body["version"] != info["version"]
            or settings.timezone != info["preview"]["timezone"]
        ):
            raise Conflict("Preview changed")
        if status()["plan_changed"] and draft["status"] == "validated":
            # A crash can separate the SQLite commit from the draft file update.
            draft = agent_store.update_draft(settings.state_dir, key, status="applied")
        if status()["plan_changed"] and op == "garmin" and not change["receipt"]:
            if change["op"] in ("cancel", "delete") or not coach._attached(path, draft):
                raise Conflict("No active session for delivery")
            if not settings.enable_garmin or not settings.enable_coach_garmin_sync:
                return {"error": "Garmin delivery disabled"}, 403
            if storage.get_runtime_value(path, "coach.delivery." + key):
                return status(), 200
            if draft["status"] != "applied" or time.time() > info["expires"]:
                raise Conflict("Approval expired")
            workout, _ = coach._definition(path, payload)
            remote = coach._remote(path, workout)
            if (
                version(
                    [
                        key,
                        draft["base_version"],
                        payload,
                        remote,
                        info["preview"],
                        info["expires"],
                    ]
                )
                != body["version"]
            ):
                raise Conflict("Definition changed")
            coach._enqueue(path, key, version(remote), {})
            agent_store.append_audit_event(
                settings.state_dir,
                event_type="coach.garmin",
                actor=actor,
                resource_id=key,
            )
            return status(), 202
        if status()["plan_changed"] or storage.get_runtime_value(
            path, "coach.delivery." + key
        ):
            return status(), 200
        if time.time() > info["expires"]:
            raise Conflict("Preview expired")
        remote = None
        text = None
        if change["op"] not in ("cancel", "delete"):
            workout, text = coach._definition(path, payload)
            remote = coach._remote(path, workout)
        if (
            version(
                [
                    key,
                    draft["base_version"],
                    payload,
                    remote,
                    info["preview"],
                    info["expires"],
                ]
            )
            != body["version"]
        ):
            raise Conflict("Workout changed. Preview again")
        with storage._connect_runtime_db(path) as conn:
            validate(conn, settings, draft)
        if op == "apply":
            if draft["status"] not in ("validated", "applied"):
                raise Conflict("Preview again")
            if text:
                existing = workshop.get_workout_definition(
                    path, workout["workout_id"], initialize=False
                )
                if not existing:
                    workshop.create_workout_definition_from_yaml(path, yaml_text=text)
                elif coach._remote(path, existing) != remote:
                    raise Conflict("Definition changed")
            if not change["receipt"]:
                finish(settings, draft)
            agent_store.update_draft(settings.state_dir, key, status="applied")
        else:
            if not settings.enable_garmin or not settings.enable_coach_garmin_sync:
                return {"error": "Garmin delivery disabled"}, 403
            if draft["status"] != "applied" or not change["receipt"]:
                raise Conflict("Approve the managed change first")
            coach._enqueue(
                path, key, version(remote), {"coach.edit." + change["old"]: key}
            )
        agent_store.append_audit_event(
            settings.state_dir,
            event_type="coach." + op,
            actor=actor,
            resource_id=key,
            payload={"change": change["op"], "version": body["version"]},
        )
        return status(), 202 if op == "garmin" else 200


def calendar(client, date):
    day = dt.date.fromisoformat(date)
    items = client.get_scheduled_workouts(day.year, day.month)["calendarItems"]
    if not isinstance(items, list) or any(
        not isinstance(x, dict) or not x.get("date") for x in items
    ):
        raise Conflict("Calendar unavailable")
    return [
        x
        for x in items
        if x["date"] == date
        and (x.get("itemType") == "workout" or x.get("workoutId") or x.get("workout"))
    ]


def wid(item):
    return str(item.get("workoutId") or (item.get("workout") or {}).get("workoutId"))


def schedule_id(item):
    value = item.get("scheduleId") or item.get("scheduledWorkoutId") or item.get("id")
    if not str(value).isdigit() or int(value) < 1:
        raise Conflict("Missing schedule identity")
    return int(value)


def verify_entry(client, item, date, workout_id):
    sid = schedule_id(item)
    detail = client.get_scheduled_workout_by_id(sid)
    if (
        detail.get("calendarDate") != date
        or wid(detail) != str(workout_id)
        or detail.get("completed")
        or detail.get("activityId")
        or item.get("activityId")
        or item.get("completed")
    ):
        raise Conflict("Schedule changed")
    return sid


def deliver(settings, draft, client, receipt, record):
    path = settings.processed_log_file
    payload = draft["payload"]
    info = draft["validation"]
    change = payload["_change"]
    old = change["receipt"]
    source = change["source"]
    target = payload["date_local"]
    op = change["op"]
    replacing = op in ("modify", "replace")
    if receipt["status"] in ("needs_review", "verified"):
        return
    if draft["status"] != "applied" or settings.timezone != info["preview"]["timezone"]:
        raise Conflict("Authorization changed")
    with storage._connect_runtime_db(path) as conn:
        validate(conn, settings, draft)
    if time.time() > info["expires"] and receipt["status"] != "checking":
        raise Conflict("Approval expired")
    if receipt["status"] == "uploading":
        raise Conflict("Uncertain upload")
    if receipt["status"] != "checking":
        remote = None
        if op not in ("cancel", "delete"):
            workout = workshop.get_workout_definition(
                path, info["preview"]["workout_code"], initialize=False
            )
            if not workout:
                raise Conflict("Definition missing")
            remote = coach._remote(path, workout)
        if (
            version(remote) != receipt["remote_hash"]
            or version(
                [
                    draft["draft_id"],
                    draft["base_version"],
                    payload,
                    remote,
                    info["preview"],
                    info["expires"],
                ]
            )
            != info["version"]
        ):
            raise Conflict("Definition or approval changed")
        items = calendar(client, source)
        matches = [x for x in items if wid(x) == str(old["workout_id"])]
        if len(matches) != 1:
            raise Conflict("Original entry missing or ambiguous")
        sid = verify_entry(client, matches[0], source, old["workout_id"])
        if old.get("schedule_id") and sid != old["schedule_id"]:
            raise Conflict("Schedule identity changed")
        if op == "reschedule" and calendar(client, target):
            raise Conflict("Destination occupied")
        if replacing:
            if receipt["status"] == "queued":
                record("uploading")
                new_id = int(client.upload_workout(remote)["workoutId"])
                if new_id <= 0 or new_id == old["workout_id"]:
                    raise Conflict("Bad upload identity")
                record("uploaded", workout_id=new_id)
            if receipt["status"] == "uploaded":
                record("scheduling")
                try:
                    client.schedule_workout(receipt["workout_id"], target)
                except Exception:  # noqa: BLE001 - verify even if the provider timed out after committing
                    record("scheduling", uncertain_response=True)
            new = [
                x
                for x in calendar(client, target)
                if wid(x) == str(receipt["workout_id"])
            ]
            if len(new) != 1:
                return retry_read(receipt, record)
            new_sid = verify_entry(client, new[0], target, receipt["workout_id"])
            if new_sid == sid:
                raise Conflict("Ambiguous replacement")
            verify_entry(client, matches[0], source, old["workout_id"])
            with storage._connect_runtime_db(path) as conn:
                validate(conn, settings, draft)
            record("checking", schedule_id=new_sid, checks=0)
        else:
            with storage._connect_runtime_db(path) as conn:
                validate(conn, settings, draft)
            record("checking", schedule_id=sid, workout_id=old["workout_id"])
        try:
            if op == "reschedule":
                client.reschedule_workout(sid, target)
            else:
                client.unschedule_workout(sid)
        except Exception:  # noqa: BLE001 - verify the calendar before reporting an uncertain write
            record("checking", uncertain_response=True)
    if any(wid(x) == str(old["workout_id"]) for x in calendar(client, source)):
        return retry_read(receipt, record)
    if replacing or op == "reschedule":
        new = [
            x for x in calendar(client, target) if wid(x) == str(receipt["workout_id"])
        ]
        if len(new) != 1 or schedule_id(new[0]) != receipt["schedule_id"]:
            return retry_read(receipt, record)
    finish(settings, draft, receipt)
    receipt["status"] = "verified"


def retry_read(receipt, record):
    checks = receipt.get("checks", 0) + 1
    record("needs_review" if checks >= 3 else receipt["status"], checks=checks)
