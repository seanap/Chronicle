"""Adapters for Chronicle's authenticated API. No listener, provider calls or jobs."""

import datetime as dt
import logging
import math
import sqlite3
from contextlib import closing

from chronicle.dashboard_data import _load_dashboard_payload_cached, dashboard_data_path
from chronicle.plan_data import _actual_miles_by_date, planned_mileage
from chronicle.storage import list_plan_days, list_plan_sessions, read_json
from chronicle.workout_workshop import list_workout_definitions

from .dashboard import DASHBOARD_OPS, _sport, report
from .engine import MAX_REQUEST, answer, integer
from .metrics import num
from .store import VERSION, compact, db, setting, utc


def _reconcile(rows, runs):
    # Dashboard local time is a wall clock. Compare it to the activity's local
    # time, never to UTC. A missing duration or distance is not evidence of rest.
    matches = {}
    ambiguous = 0
    by_day = {}
    for run in runs:
        by_day.setdefault(run["date"], []).append(run)
    for row in rows:
        choices = []
        for run in by_day.get(row["date"], []):
            if not run.get("start") or not row.get("start_date_local"):
                continue
            a = dt.datetime.fromisoformat(row["start_date_local"]).replace(tzinfo=None)
            b = dt.datetime.fromisoformat(run["start"]).replace(tzinfo=None)
            if abs((a - b).total_seconds()) > 90:
                continue
            if None in (row.get("distance"), run.get("m")) or abs(row["distance"] - run["m"]) > max(
                30, run["m"] * 0.03
            ):
                continue
            if (
                row.get("moving_time")
                and run.get("timer")
                and abs(row["moving_time"] - run["timer"]) > max(60, run["timer"] * 0.1)
            ):
                continue
            choices.append(run["id"])
        if len(choices) == 1:
            matches[choices[0]] = matches.get(choices[0], 0) + 1
        elif len(choices) > 1:
            ambiguous += 1
    unique = sum(count == 1 for count in matches.values())
    ambiguous += sum(count for count in matches.values() if count > 1)
    return dict(
        runs=len(rows),
        matched=unique,
        ambiguous=ambiguous,
        unmatched=len(rows) - unique - ambiguous,
        unmatched_fit=len(runs) - unique,
        method="local time, distance, moving vs timer",
    )


class Context:
    def __init__(self, settings):
        self.settings = settings
        self.dashboard = None
        self.actuals = None

    def _dashboard(self):
        if self.dashboard is None:
            self.dashboard = _load_dashboard_payload_cached(dashboard_data_path(self.settings)) or {}
        return self.dashboard

    def _plan(self, first, last):
        if self.actuals is None:
            raw = self._dashboard().get("activities")
            self.actuals = _actual_miles_by_date(raw if isinstance(raw, list) else [])
        span = dict(start_date=str(first), end_date=str(last))
        rows = list_plan_days(self.settings.processed_log_file, **span)
        sessions = list_plan_sessions(self.settings.processed_log_file, **span)
        days = {row["date_local"]: dict(row) for row in rows}
        for date in self.actuals:
            if str(first) <= date <= str(last):
                days.setdefault(date, {"date_local": date})
        for date, row in days.items():
            row["planned_total_miles"], _ = planned_mileage(row, sessions.get(date, []))
            if date in self.actuals:
                row["actual_total_miles"] = self.actuals[date]
                row["actual_source"] = "dashboard"
            elif row.get("actual_total_miles") is not None:
                row["actual_source"] = "plan"
        return [days[key] for key in sorted(days)], sessions

    def __call__(self, op, q, end):
        if op in ("paces", "equivalent"):
            from chronicle.pace_workshop import (
                DEFAULT_MARATHON_GOAL,
                calculate_race_equivalency,
                training_paces_for_goal,
            )
            from chronicle.storage import get_plan_setting

            if op == "equivalent":
                import re

                if (
                    q["distance"] not in ("1mi", "2mi", "5k", "10k", "15k", "10mi", "hm", "marathon")
                    or not isinstance(q["race_time"], str)
                    or not re.fullmatch(r"(?:[0-9]{1,2}:)?[0-9]{1,2}:[0-5][0-9]", q["race_time"])
                ):
                    raise ValueError()
                result = calculate_race_equivalency(q["distance"], q["race_time"])
                return dict(
                    source="Chronicle Pace Workshop",
                    input=result["input"],
                    table_time=result["matched_distance_time"],
                    rounding_s=result["matched_distance_delta_seconds"],
                    equivalents=result["race_equivalency"],
                    caution="Nearest table row. An equivalent is not a prediction or evidence of readiness.",
                )
            value = get_plan_setting(
                self.settings.processed_log_file, "pace_workshop.marathon_goal", None
            )
            result = training_paces_for_goal(value or DEFAULT_MARATHON_GOAL)
            return dict(
                source="Chronicle Pace Workshop",
                configured=bool(value),
                marathon_goal=result["input_marathon_goal"],
                table_goal=result["matched_marathon_goal"],
                unit="min/mi",
                targets={"P($" + row["key"] + ")": row["display"] for row in result["canonical_paces"]},
                hr="H(z1) through H(z5) use Garmin zones",
            )
        if op == "workouts":
            if "workout_code" in q:
                from chronicle.coach_actions import (
                    _definition,
                    _remote,
                    workout_details,
                )

                if "limit" in q or "offset" in q:
                    raise ValueError()
                path = self.settings.processed_log_file
                workout, _ = _definition(path, q)
                return dict(
                    source="Chronicle Workout Workshop",
                    code=q["workout_code"],
                    **workout_details(path, workout, _remote(path, workout)),
                )
            start = integer(q.get("offset", 0), 0, 9999)
            count = integer(q.get("limit", 8), 1, 20)
            library = [
                w
                for w in list_workout_definitions(self.settings.processed_log_file, initialize=False)
                if not w.get("invalid") and (w.get("workout_type") == "run" or w.get("strength"))
            ]
            return dict(
                source="Chronicle Workout Workshop",
                total=len(library),
                offset=start,
                workouts=[
                    dict(code=w["workout_id"], label=w["label"][:80])
                    for w in library[start : start + count]
                ],
            )
        if op == "training":
            latest = read_json(self.settings.latest_json_file) or {}
            ctx = latest.get("template_context") or {}
            training = ctx.get("training") or {}
            fields = (
                "resting_hr",
                "sleep_score",
                "readiness_score",
                "recovery_time_hours",
                "acute_load",
                "chronic_load",
                "load_ratio",
                "weekly_training_load",
                "aerobic_te",
                "anaerobic_te",
            )

            def usable(v):
                return v if type(v) in (int, float) and math.isfinite(v) else None

            values = {key: usable(training.get(key)) for key in fields}
            return dict(
                source="Garmin via Chronicle latest activity cache",
                coverage="unverified",
                updated_at=latest.get("updated_at_utc"),
                activity_start=latest.get("activity_start_date"),
                metrics=values,
                available=sum(x is not None for x in values.values()),
                caveat="Snapshot at last processing. Provider scores can refer to a different activity or day.",
            )
        if op == "plan_totals":
            first = end - dt.timedelta(days=integer(q["days"], 1, 42) - 1)
            days, _ = self._plan(first, end)

            def values(key):
                return [row[key] for row in days if row.get(key) is not None]

            planned, actual = values("planned_total_miles"), values("actual_total_miles")
            paired = [
                row
                for row in days
                if None not in (row.get("planned_total_miles"), row.get("actual_total_miles"))
            ]
            return dict(
                planned_mi=num(sum(planned)) if planned else None,
                planned_days=len(planned),
                actual_mi=num(sum(actual)) if actual else None,
                actual_days=len(actual),
                paired_days=len(paired),
                paired_delta_mi=num(
                    sum(row["actual_total_miles"] - row["planned_total_miles"] for row in paired)
                )
                if paired
                else None,
            )
        if op == "plan":
            # Here date is the inclusive first day, unlike the dashboard through-date.
            last = end + dt.timedelta(days=integer(q.get("days", 7), 1, 14) - 1)
            days, sessions = self._plan(end, last)
            fields = (
                "date_local",
                "planned_total_miles",
                "actual_total_miles",
                "actual_source",
                "run_type",
                "is_complete",
            )
            return dict(
                source="Chronicle Plan",
                range=[str(end), str(last)],
                days=[
                    {
                        **{k: day.get(k) for k in fields},
                        "sessions": [
                            {
                                k: s.get(k)
                                for k in ("ordinal", "planned_miles", "run_type", "workout_code")
                            }
                            for s in sessions.get(day["date_local"], [])
                        ],
                    }
                    for day in days
                ],
            )
        if op in DASHBOARD_OPS:
            return report(self._dashboard(), {**q, "op": op}, end)
        raw = self._dashboard().get("activities")
        if not isinstance(raw, list):
            return {"source": "Chronicle dashboard", "coverage": "unknown", "error": "cache unavailable"}
        first = q.get("first") or end - dt.timedelta(days=integer(q.get("days", 7), 1, 366) - 1)
        rows = [row for row in raw if str(first) <= row.get("date", "") <= str(end)]
        payload = dict(
            source="Chronicle dashboard (Strava cache)",
            coverage="unverified",
            checked=self.dashboard.get("validated_at") or self.dashboard.get("generated_at"),
            range=[str(first), str(end)],
        )
        if op != "reconcile":
            raise ValueError()
        return {**payload, **_reconcile([r for r in rows if _sport(r) == "running"], q["runs"])}


def query(settings, request):
    path = settings.state_dir / "coach" / "coach.db"
    if path.is_file():
        conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)
    else:
        conn = db(":memory:")
    with closing(conn):
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        data = answer(conn, request, context=Context(settings))
        invalid = isinstance(data, dict) and data.get("error") in (
            "invalid request or unavailable range",
            "request too large",
            "narrow query",
            "query time limit, narrow the range",
        )
        envelope = {
            "version": VERSION,
            "utc": dt.datetime.now(dt.timezone.utc).isoformat(),
            "revision": setting(conn, "revision", "0"),
            "indexed_at": utc(int(setting(conn, "last_scan", 0))),
            "data": data,
        }
        return envelope, 400 if invalid else 200


def invoke(settings, action, params, actor):
    """Shared Coach API after the transport verifies identity and scope."""
    from chronicle.coach_actions import Conflict, dispatch

    if not settings.enable_coach:
        return {"error": "Coach disabled"}, 404
    try:
        if not isinstance(params, dict) or len(compact(params).encode()) > MAX_REQUEST:
            return {"error": "Expected up to 4096 bytes of named parameters"}, 400
        if action == "query":
            return query(settings, params)
        return dispatch(settings, action, params, actor)
    except Conflict as exc:
        return {"error": str(exc)}, 409
    except (ValueError, TypeError, KeyError, OverflowError, RecursionError):
        return {"error": "Invalid request. Check operation, date, workout steps and confirmation."}, 400
    except Exception as exc:
        logging.getLogger(__name__).warning("Coach action unavailable (%s)", type(exc).__name__)
        return {"error": "Chronicle unavailable. Check status before retrying."}, 503
