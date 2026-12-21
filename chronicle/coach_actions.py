"""Narrow, versioned assistant actions over the existing Plan and Workout stores."""

import datetime as dt
import hashlib
import json
import math
import re
import time
from contextlib import contextmanager
from uuid import uuid4
from zoneinfo import ZoneInfo

import yaml

from . import agent_store, storage
from . import workout_workshop as workshop
from .garmin_sync_queue import build_running_workout
from .pace_workshop import DEFAULT_MARATHON_GOAL
from .plan_data import planned_mileage


class Conflict(ValueError):
    pass


def version(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[
        :32
    ]


def _keys(body, required, optional=()):
    if (
        not isinstance(body, dict)
        or not set(required) <= body.keys()
        or set(body) - set(required) - set(optional)
    ):
        raise ValueError("Unexpected or missing fields")


def _code(raw):
    if not isinstance(raw, str) or not re.fullmatch("[a-z0-9][a-z0-9_-]{0,79}", raw):
        raise ValueError("Use a Chronicle workout code")
    return raw


def _duration(value):
    if not isinstance(value, str) or not re.fullmatch(
        r"\d{1,6}(?:\.\d{1,4})?\s?(?:s|sec|min|m|mi|km)", value, re.I
    ):
        raise ValueError("Use a number followed by s, min, m, km or mi")
    return value


def _steps(items, *, grouped=False):
    if not isinstance(items, list) or not 1 <= len(items) <= 30:
        raise ValueError("Provide 1-30 steps")
    steps = []
    for row in items:
        if isinstance(row, dict) and "steps" in row:
            _keys(row, {"repeat", "steps"})
            if grouped or type(row["repeat"]) is not int or not 2 <= row["repeat"] <= 30:
                raise ValueError("Use one level of repeated groups")
            children = _steps(row["steps"], grouped=True)
            steps.append({f"repeat({row['repeat']})": children})
            continue
        _keys(row, {"type", "duration"}, {"repeat", "recovery", "target"})
        if row["type"] not in ("warmup", "run", "cooldown", "recovery", "rest"):
            raise ValueError("Unsupported running step")
        value = _duration(row["duration"])
        if "target" in row:
            target = row["target"]
            if not isinstance(target, str) or not re.fullmatch(
                r"(H\([zZ][1-5]\)|P\(\$[a-zA-Z0-9_-]{1,30}\))", target
            ):
                raise ValueError("Use a Chronicle pace token or heart rate zone")
            value += " @" + target
        step = {row["type"]: value}
        repeat = row.get("repeat", 1)
        if type(repeat) is not int or not 1 <= repeat <= 30:
            raise ValueError("Repeat must be 1-30")
        if repeat > 1:
            inner = [step]
            if "recovery" in row:
                inner.append({"recovery": _duration(row["recovery"])})
            step = {f"repeat({repeat})": inner}
        elif "recovery" in row:
            raise ValueError("Recovery in a repeat requires repeat > 1")
        steps.append(step)
    return steps


def _new_workout(spec):
    advanced = isinstance(spec, dict) and spec.get("type") == "structured_run"
    _keys(spec, {"label", "steps"}, {"type","refs","description","miles"} if advanced else {"type"})
    label = spec["label"]
    if not isinstance(label, str) or not re.fullmatch(r"[\w ,.()+-]{1,60}", label) or not label.strip():
        raise ValueError("Invalid workout label")
    if advanced:
        from copy import deepcopy
        text = yaml.safe_dump(dict(workout_id="coach-"+version(spec)[:16],
            workout=dict(type="Run", name=label, steps=deepcopy(spec["steps"]), prescription=spec)))
        return workshop.parse_workout_yaml_document(text), text
    if spec.get("type") == "strength":
        text = yaml.safe_dump({"workout_id":"coach-"+version(spec)[:16], "run_type_default":"Strength",
            "workout":{"type":"Strength","name":label,"steps":spec["steps"]}}, sort_keys=False)
        return workshop.parse_workout_yaml_document(text),text
    if spec.get("type","run")!="run":
        raise ValueError("Expected run or strength")
    steps = _steps(spec["steps"])
    code = "coach-" + version(spec)[:16]
    text = yaml.safe_dump(
        {
            "workout_id": code,
            "run_type_default": "SOS",
            "workout": {"type": "Run", "name": label, "steps": steps},
        },
        sort_keys=False,
    )
    return workshop.parse_workout_yaml_document(text), text


def _definition(path, body):
    if "workout" in body:
        workout, text = _new_workout(body["workout"])
    else:
        workout = workshop.get_workout_definition(path, _code(body["workout_code"]), initialize=False)
        text = None
    if not workout or workout.get("invalid") or workout.get("workout_type") not in {"run","strength"}:
        raise ValueError("A valid running or strength workout is required")
    return workout, text


def _goal_pace(path):
    from .pace_workshop import parse_duration_to_seconds
    from .prescription import MILE, PrescriptionError

    goal = storage.get_plan_setting(path, "pace_workshop.marathon_goal", None)
    if not goal:
        raise PrescriptionError("Configure a marathon goal or supply an explicit pace:MP")
    return parse_duration_to_seconds(goal) * MILE / 42195


def _remote(path, workout):
    refs = workout.get("prescription", {}).get("refs", {})
    if "pace:configuredMP" in refs and refs["pace:configuredMP"] != _goal_pace(path):
        raise Conflict("Marathon goal changed. Preview again.")
    if workout.get("workout_type") == "strength":
        from .strength import payload
        return payload(workout)
    goal = storage.get_plan_setting(path, "pace_workshop.marathon_goal", DEFAULT_MARATHON_GOAL)
    return build_running_workout(workout, goal)


def workout_details(path, workout, remote):
    if workout.get("workout_type")=="strength":
        return dict(label=workout["label"],type="strength",steps=workout["structured_steps"],
            garmin_steps=len(remote["workoutSegments"][0]["workoutSteps"]),
            target_units="kg, seconds, reps. rest_s between rounds only. Estimated time assumes 3 s/rep.")
    goal = storage.get_plan_setting(path, "pace_workshop.marathon_goal", DEFAULT_MARATHON_GOAL)
    if "prescription" in workout:
        from .prescription import compile_run
        spec = workout["prescription"]
        return dict(**spec, calculated=compile_run(spec)[1],
                    warning="Device support unverified. Null totals depend on execution.")
    resolved = workshop.collect_workout_target_references(workout, goal)
    return {
        "label": workout["label"],
        "steps": workout["structured_steps"],
        "resolved_targets": {v["raw"]: v["display"] for v in resolved},
        "target_units": "Pace min/mi or Garmin HR zone",
        "garmin_steps": len(remote["workoutSegments"][0]["workoutSteps"]),
    }


def _snapshot(conn, date):
    day = conn.execute("SELECT * FROM plan_days WHERE date_local=?", (date,)).fetchone()
    sessions = conn.execute(
        "SELECT * FROM plan_sessions WHERE date_local=? ORDER BY ordinal,session_id", (date,)
    ).fetchall()
    record = dict(day) if day else {}
    items = [dict(row) for row in sessions]
    return record, items, version([record, items])


def _validate_date(settings, value):
    if not isinstance(value, str) or dt.date.fromisoformat(value).isoformat() != value:
        raise ValueError("Use a local YYYY-MM-DD date")
    if dt.date.fromisoformat(value) < dt.datetime.now(ZoneInfo(settings.timezone)).date():
        raise ValueError("Pick today or a future date")


def _resolve(path, body):
    miles = body["planned_miles"]
    if isinstance(body.get("workout"), dict) and body["workout"].get("type") == "structured_run":
        spec = {"miles": miles, **body["workout"]}
        refs = spec.get("refs", {})
        if isinstance(refs, dict) and refs.get("pace:configuredMP") == "goal":
            spec["refs"] = {**refs, "pace:configuredMP": _goal_pace(path)}
        body = dict(body, workout=spec)
    workout, _ = _definition(path, body)
    if "prescription" in workout and workout["prescription"].get("miles") != miles:
        raise ValueError("Re-preview with matching mileage")
    strength = workout["workout_type"]=="strength"
    if type(miles) not in (int, float) or not math.isfinite(miles) or (miles != 0 if strength else not 0.01 <= miles <= 200):
        raise ValueError("Strength requires zero miles. Runs require positive mileage.")
    remote = _remote(path, workout)
    return body, workout, remote


def _draft(settings, body, actor):
    _keys(body, {"date_local", "planned_miles"}, {"workout_code", "workout"})
    if ("workout_code" in body) == ("workout" in body):
        raise ValueError("Provide either an existing code or new workout")
    date = body["date_local"]
    _validate_date(settings, date)
    path = settings.processed_log_file
    body, workout, remote = _resolve(path, body)
    miles = body["planned_miles"]
    with storage._connect_runtime_db(path) as conn:
        conn.execute("BEGIN")
        day, sessions, base = _snapshot(conn, date)
    code = workout["workout_id"]
    if day.get("is_complete") or any(s["workout_code"] == code for s in sessions):
        raise Conflict("Completed day or workout already attached")
    prior_miles, carry = planned_mileage(day, sessions)
    preview = {
        "date_local": date,
        "timezone": settings.timezone,
        "workout_code": code,
        **workout_details(path, workout, remote),
        "previous_sessions": len(sessions),
        "preserved_day_only_miles": carry,
        "add_miles": miles,
        "new_total_miles": round((prior_miles or 0) + miles, 4),
        "garmin_enabled": settings.enable_garmin and settings.enable_coach_garmin_sync,
    }
    return _save_preview(settings,body,actor,base,remote,preview,code)


def _save_preview(settings,body,actor,base,remote,preview,code):
    if len(json.dumps(preview, ensure_ascii=True).encode()) > 5800:
        raise ValueError("Preview too large")
    draft = agent_store.create_draft(
        settings.state_dir,
        resource_kind="coach_session",
        payload=body,
        base_version=base,
        requested_by=actor,
        source="coach",
        title=code,
    )
    expires = int(time.time()) + 1800
    token = version([draft["draft_id"], base, body, remote, preview, expires])
    agent_store.update_draft(
        settings.state_dir,
        draft["draft_id"],
        status="validated",
        validation={
            "valid": True,
            "preview": preview,
            "version": token,
            "expires": expires,
            "remote_hash": version(remote),
        },
    )
    agent_store.append_audit_event(
        settings.state_dir, event_type="coach.preview", actor=actor, resource_id=draft["draft_id"]
    )
    return {
        "status": "preview",
        "draft_id": draft["draft_id"],
        "version": token,
        "expires_utc": dt.datetime.fromtimestamp(expires, dt.timezone.utc).isoformat(),
        "preview": preview,
    }, 201


@contextmanager
def _lock(path):
    owner = uuid4().hex
    if not storage.acquire_runtime_lock(path, "coach.plan", owner, 120):
        raise Conflict("Plan is busy, refresh status")
    try:
        yield
    finally:
        storage.release_runtime_lock(path, "coach.plan", owner)


def _append(settings, draft, workout, text):
    path = settings.processed_log_file
    body = draft["payload"]
    date = body["date_local"]
    code = workout["workout_id"]
    now = dt.datetime.now(dt.timezone.utc).isoformat()
    session_id = "coach-" + version(draft["draft_id"])
    existing = workshop.get_workout_definition(path, code, initialize=False)
    if existing and _remote(path, existing) != _remote(path, workout):
        raise Conflict("Workout definition changed")
    with storage._connect_runtime_db(path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        day, sessions, base = _snapshot(conn, date)
        if any(s["session_id"] == session_id for s in sessions):
            return
        if base != draft["base_version"]:
            raise Conflict("Plan changed. Preview again")
        if text and not existing:
            workshop.create_workout_definition_from_yaml(path, yaml_text=text)
        kind = "Strength" if workout["workout_type"]=="strength" else "SOS"
        # Preserve existing IDs, actuals, source activities, completion and private notes.
        conn.execute(
            """INSERT INTO plan_days (date_local,timezone,run_type,planned_total_miles,updated_at_utc)
                        VALUES(?,?,?,?,?) ON CONFLICT(date_local) DO UPDATE SET
                        planned_total_miles=excluded.planned_total_miles,
                        run_type=coalesce(plan_days.run_type,excluded.run_type),updated_at_utc=excluded.updated_at_utc""",
            (date, settings.timezone, kind, draft["validation"]["preview"]["new_total_miles"], now),
        )
        ordinal = max([s["ordinal"] for s in sessions] + [0]) + 1
        carry = draft["validation"]["preview"]["preserved_day_only_miles"]
        if carry:
            # The Plan UI displays the sum of positive sessions when any exist.
            # Preserve an existing day-only target as its own unstructured block.
            conn.execute(
                """INSERT INTO plan_sessions (session_id,date_local,ordinal,planned_miles,
                          run_type,updated_at_utc) VALUES(?,?,?,?,?,?)""",
                ("prior-" + version(draft["draft_id"]), date, ordinal, carry, day.get("run_type"), now),
            )
            ordinal += 1
        conn.execute(
            """INSERT INTO plan_sessions (session_id,date_local,ordinal,planned_miles,
                        run_type,workout_code,updated_at_utc) VALUES(?,?,?,?,?,?,?)""",
            (
                session_id,
                date,
                ordinal,
                body["planned_miles"],
                kind,
                code,
                now,
            ),
        )


def _get(settings, draft_id):
    if not isinstance(draft_id, str) or not re.fullmatch(r"draft_\d{8}T\d{6}Z_[a-f0-9]{8}", draft_id):
        raise ValueError("Invalid draft ID")
    draft = agent_store.get_draft(settings.state_dir, draft_id)
    if not draft or draft.get("resource_kind") not in ("coach_session","coach_calendar") or not draft.get("validation"):
        raise Conflict("Preview is unavailable or was edited")
    return draft


def _receipt(settings, draft):
    info = draft["validation"]
    receipt = storage.get_runtime_value(
        settings.processed_log_file, "coach.delivery." + draft["draft_id"], {}
    )
    return dict(
        draft_id=draft["draft_id"],
        status=draft["status"],
        version=info["version"],
        date_local=info["preview"]["date_local"],
        workout_code=info["preview"]["workout_code"],
        garmin=receipt.get("status", "not_requested"),
    )


def _attached(path, draft):
    preview = draft["validation"]["preview"]
    date = preview["date_local"]
    day = storage.get_plan_day(path,date_local=date) or {}
    if day.get("is_complete") or day.get("actual_total_miles") is not None:
        return False
    sessions = storage.list_plan_sessions(path, start_date=date, end_date=date).get(date, [])
    return any(
        s["session_id"] == "coach-" + version(draft["draft_id"])
        and s["workout_code"] == preview["workout_code"]
        and s["planned_miles"] == preview["add_miles"]
        and s.get("actual_miles") is None and not s.get("source_activity_id")
        for s in sessions
    )


def _calendar(settings, body, actor):
    _keys(body, {"templates", "calendar"})
    templates, rows = body["templates"], body["calendar"]
    if (
        not isinstance(templates, list)
        or not isinstance(rows, list)
        or not 1 <= len(rows) <= 42
    ):
        raise ValueError()
    children = []
    summary = []
    dates = set()
    for index, row in enumerate(rows):
        if not isinstance(row, list) or len(row) not in (1, 3):
            raise ValueError()
        date = row[0]
        _validate_date(settings, date)
        if date in dates:
            raise Conflict("Use separate previews for multiple sessions on one date")
        dates.add(date)
        if len(row) == 1:
            summary.append([date, "rest annotation only"])
            continue
        _, slot, miles = row
        if type(slot) != int or not 0 <= slot < len(templates):
            raise ValueError()
        template = templates[slot]
        data = (
            {"workout_code": template}
            if isinstance(template, str)
            else {"workout": template}
        )
        try:
            result, _ = _draft(
                settings, dict(date_local=date, planned_miles=miles, **data), actor
            )
        except ValueError as exc:
            from .prescription import PrescriptionError

            reason = (
                str(exc)
                if isinstance(exc, (Conflict, PrescriptionError))
                else "Check date, mileage and template"
            )
            raise Conflict(f"Row {index + 1}: {reason}") from exc
        preview = result["preview"]
        if not children:
            first_expiry = result["expires_utc"]
        children.append([result["draft_id"], result["version"]])
        summary.append(
            [
                date,
                slot,
                miles,
                preview["new_total_miles"],
                preview["previous_sessions"],
                preview.get("calculated", {}).get("total_m"),
            ]
        )
    if not children:
        raise ValueError()
    parent = agent_store.create_draft(
        settings.state_dir,
        resource_kind="coach_calendar",
        payload={"children": children},
        base_version=version(children),
        requested_by=actor,
        source="coach",
        title="Running calendar",
    )
    key = parent["draft_id"]
    token = version([key, children])
    agent_store.update_draft(
        settings.state_dir,
        key,
        status="validated",
        validation={"valid": True, "version": token},
    )
    return dict(
        draft_id=key,
        version=token,
        status="preview",
        calendar=summary,
        columns=[
            "date",
            "template",
            "add_mi",
            "day_mi",
            "prior_sessions",
            "exact_m_or_null",
        ],
        expires_by=first_expiry,
    ), 201


def _calendar_action(settings, action, body, actor, parent):
    children = parent["payload"]["children"]
    token = version([parent["draft_id"], children])
    if token != parent["validation"]["version"]:
        raise Conflict("Calendar changed")
    if action != "status":
        _keys(body, {"draft_id", "version", "confirmed"}, {"authorization"})
        if body["version"] != token or body["confirmed"] is not True:
            raise ValueError()
    rows = []
    failed = False
    for key, expected in children:
        child = _get(settings, key)
        if (
            child["resource_kind"] != "coach_session"
            or child["validation"]["version"] != expected
        ):
            raise Conflict("Session changed")
        if action != "status":
            try:
                result, status = dispatch(
                    settings, action, dict(body, draft_id=key, version=expected), actor
                )
                if status >= 400:
                    return result, status
            except Conflict:
                failed = True
                rows.append(
                    [
                        child["validation"]["preview"]["date_local"],
                        "conflict",
                        "check status",
                    ]
                )
                continue
        else:
            result = _receipt(settings, child)
        rows.append([result["date_local"], result["status"], result["garmin"]])
    return dict(status="partial" if failed else "processed", sessions=rows), 200


def dispatch(settings, action, body, actor):
    if action == "preview" and "calendar" in body:
        return _calendar(settings, body, actor)
    if action in ("status", "apply", "garmin"):
        parent = _get(settings, body.get("draft_id"))
        if "_change" in parent["payload"]:
            from . import coach_changes
            return coach_changes.action(settings,action,body,actor,parent)
        if parent["resource_kind"] == "coach_calendar":
            if action == "status":
                _keys(body,{"draft_id"})
            return _calendar_action(settings,action,body,actor,parent)
    if action == "preview":
        from .prescription import PrescriptionError
        try:
            if "change" in body:
                from . import coach_changes
                return coach_changes.prepare(settings,body,actor)
            return _draft(settings, body, actor)
        except PrescriptionError as exc:
            return {"error": str(exc), "code": "invalid_prescription"}, 400
    if action == "status":
        _keys(body, {"draft_id"})
        return _receipt(settings, _get(settings, body["draft_id"])), 200
    if action not in ("apply", "garmin"):
        raise ValueError()
    _keys(body, {"draft_id", "version", "confirmed"}, {"authorization"})
    consent = body.get("authorization","followup")
    if consent not in ("original_request","followup"):
        raise ValueError("Invalid authorization source")
    if body["confirmed"] is not True:
        raise ValueError("Explicit confirmation required")
    path = settings.processed_log_file
    with _lock(path):
        draft = _get(settings, body["draft_id"])
        info = draft["validation"]
        if body["version"] != info["version"]:
            raise Conflict("Preview changed")
        if action == "apply" and draft["status"] == "applied":
            return _receipt(settings, draft), 200
        if time.time() > info["expires"]:
            raise Conflict("Preview expired")
        _validate_date(settings, info["preview"]["date_local"])
        workout, text = _definition(path, draft["payload"])
        remote = _remote(path, workout)
        if (
            version(
                [
                    draft["draft_id"],
                    draft["base_version"],
                    draft["payload"],
                    remote,
                    info["preview"],
                    info["expires"],
                ]
            )
            != body["version"]
            or settings.timezone != info["preview"]["timezone"]
        ):
            raise Conflict("Plan, workout or pace targets changed")
        if action == "apply":
            if draft["status"] != "validated":
                raise Conflict("Preview again")
            _append(settings, draft, workout, text)
            draft = agent_store.update_draft(
                settings.state_dir, draft["draft_id"], status="applied", apply_result={"saved": True}
            )
        else:
            if not settings.enable_garmin or not settings.enable_coach_garmin_sync:
                return {"error": "Garmin delivery disabled"}, 403
            if draft["status"] != "applied" or not _attached(path, draft):
                raise Conflict("Apply and verify the planned workout first")
            key = "coach.delivery." + draft["draft_id"]
            if storage.get_runtime_value(path, key):
                return _receipt(settings, draft), 200
            _enqueue(path,draft["draft_id"],version(remote),{})
        agent_store.append_audit_event(
            settings.state_dir,
            event_type="coach." + action,
            actor=actor,
            resource_id=draft["draft_id"],
            payload={"reported_authorization": consent, "version": body["version"]},
        )
        return _receipt(settings, draft), 202 if action == "garmin" else 200


def _enqueue(path, draft_id, remote_hash, extra):
    key = "coach.delivery." + draft_id
    pending = storage.get_runtime_value(path, "coach.pending")
    backlog = storage.get_runtime_value(path, "coach.backlog", [])
    if len(backlog) >= 100:
        raise Conflict("Delivery queue full")
    if pending:
        backlog.append(draft_id)
    storage.set_runtime_values(
        path,
        {
            **extra,
            key: {"status": "queued", "remote_hash": remote_hash},
            "coach.pending": pending or draft_id,
            "coach.backlog": backlog,
        },
    )
    if not storage.get_runtime_value(path, key):
        raise RuntimeError("Queue unavailable")


def process_pending(settings, get_client):
    """Only the Chronicle worker calls Garmin. Never retry an uncertain POST."""
    from .garmin_sync_queue import deliver_running_workout

    path = settings.processed_log_file
    draft_id = storage.get_runtime_value(path, "coach.pending")
    if (
        not draft_id
        or not settings.enable_coach_garmin_sync
        or not settings.enable_garmin
    ):
        return
    key = "coach.delivery." + draft_id
    owner = uuid4().hex
    if not storage.acquire_runtime_lock(path, "coach.send", owner, 600):
        return
    try:
        receipt = storage.get_runtime_value(path, key)
        if not receipt or storage.get_runtime_value(path, "coach.pending") != draft_id:
            return

        def record(status, **fields):
            receipt.update(status=status, **fields)
            storage.set_runtime_value(path, key, receipt)
            if storage.get_runtime_value(path, key) != receipt:
                raise RuntimeError("Delivery checkpoint failed")

        try:
            draft = _get(settings, draft_id)
            if receipt["status"] in ("verified", "needs_review"):
                pass
            elif draft["payload"].get("_change", {}).get("receipt"):
                from . import coach_changes

                try:
                    coach_changes.deliver(
                        settings, draft, get_client(), receipt, record
                    )
                except Conflict:
                    record("needs_review", no_write=receipt["status"] == "queued")
                except Exception:
                    # A failed read can be retried from its checkpoint. Never repeat a write.
                    if receipt["status"] in ("queued", "checking", "scheduling"):
                        coach_changes.retry_read(receipt, record)
                    else:
                        record("needs_review")
                    raise
            else:
                preview = draft["validation"]["preview"]
                _validate_date(settings, preview["date_local"])
                workout = workshop.get_workout_definition(
                    path, preview["workout_code"], initialize=False
                )
                if (
                    draft["status"] != "applied"
                    or not _attached(path, draft)
                    or not workout
                ):
                    raise Conflict("Plan changed")
                remote = _remote(path, workout)
                if version(remote) != receipt["remote_hash"] or (
                    receipt["status"] in ("queued", "uploaded")
                    and time.time() > draft["validation"]["expires"]
                ):
                    raise Conflict("Approval expired or definition changed")
                client = get_client()
                if "prescription" in workout and receipt["status"] == "queued":
                    day = dt.date.fromisoformat(preview["date_local"])
                    try:
                        items = client.get_scheduled_workouts(day.year, day.month)[
                            "calendarItems"
                        ]
                        if not isinstance(items, list) or any(
                            not isinstance(item, dict)
                            or not item.get("date")
                            or (
                                item["date"] == day.isoformat()
                                and (
                                    item.get("itemType") == "workout"
                                    or item.get("workoutId")
                                    or item.get("workout")
                                )
                            )
                            for item in items
                        ):
                            record("needs_review")
                    except Exception:
                        record("needs_review")
                        raise
                deliver_running_workout(
                    client, preview["date_local"], remote, receipt, record
                )
        except (ValueError, KeyError, TypeError):
            record("needs_review")
        if receipt["status"] in ("verified", "needs_review"):
            agent_store.append_audit_event(
                settings.state_dir,
                event_type="coach.garmin." + receipt["status"],
                actor="worker",
                resource_id=draft_id,
            )
            with _lock(path):
                if receipt.get("no_write"):
                    storage.delete_runtime_value(
                        path, "coach.edit." + draft["payload"]["_change"]["old"]
                    )
                backlog = storage.get_runtime_value(path, "coach.backlog", [])
                if backlog:
                    storage.set_runtime_values(
                        path,
                        {"coach.pending": backlog[0], "coach.backlog": backlog[1:]},
                    )
                else:
                    storage.delete_runtime_value(path, "coach.pending")
    finally:
        storage.release_runtime_lock(path, "coach.send", owner)
