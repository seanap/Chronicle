"""Bounded analytics shared by Chronicle's agent API, local CLI and optional Drive."""

import datetime as dt
import json
import re
import statistics
import time
from contextlib import closing

from .dashboard import DASHBOARD_OPS
from .fit import DECODER, TZ
from .metrics import (
    DERIVED,
    FIELDS,
    UNITS,
    _stopped,
    best,
    cut,
    integer,
    mile,
    num,
    reps,
    summarize,
)
from .store import VERSION, compact, coverage, db, ingest, load

MAX_REQUEST = 4096
MAX_ANSWER = 7500
STATS = ["mean", "median", "p25", "p75", "min", "max"]
SELECT = {"date", "id"}
WINDOW = SELECT | {"a", "b", "cols"}
OPS = {
    **DASHBOARD_OPS,
    "exercises": {"search","equipment","muscle","limit","offset"},
    "recent": {"limit", "date"},
    "week": {"days", "date", "calendar"},
    "coverage": {"since", "date"},
    "laps": SELECT | {"offset", "limit", "cols"},
    "window": WINDOW,
    "curve": WINDOW | {"seconds", "by"},
    "mile": WINDOW,
    "reps": SELECT | {"starts", "duration", "cols", "sensitivity"},
    "samples": WINDOW,
    "aggregate": {
        "since",
        "date",
        "exclude_m",
        "filters",
        "stats",
        "block_s",
        "cols",
        "warmup_s",
        "lag_s",
        "group_by",
        "bins",
        "weight",
        "offset",
        "limit",
        "pair",
        "surface",
    },
    "progress": {
        "date",
        "days",
        "baseline",
        "months_ago",
        "filters",
        "block_s",
        "cols",
        "warmup_s",
        "lag_s",
        "offset",
        "limit",
        "min_runs",
    },
    "hill_history": {
        "date",
        "days",
        "baseline",
        "months_ago",
        "duration",
        "min_grade_pct",
        "cols",
        "limit",
    },
    "peak": {"date", "days", "target_s", "surface"},
    "fields": SELECT,
    "capabilities": {"topic"},
    "compare": {"queries"},
    "plan": {"date", "days"},
    "load": {"date", "fast_mps"},
    "history": {"date", "days", "by", "seconds", "distance_m"},
    "fitness": WINDOW | {"warmup_s", "lag_s"},
    "hills": SELECT | {"duration", "cols", "starts"},
    "gap": SELECT,
    "track": SELECT,
    "treadmill": SELECT | {"lag_s"},
    "matched": {"segments", "lag_s", "cols"},
    "workouts": {"offset", "limit", "workout_code"},
    "paces": set(),
    "equivalent": {"distance", "race_time"},
    "training": set(),
}


def strict_json(raw, *, limit=MAX_REQUEST):
    def pairs(items):
        obj = dict(items)
        if len(obj) != len(items):
            raise ValueError("duplicate keys")
        return obj

    def reject(_):
        raise ValueError("nonfinite")

    if isinstance(raw, bytes):
        raw = raw.decode("utf-8")
    if len(raw.encode()) > limit:
        raise ValueError("request too large")
    obj = json.loads(raw, object_pairs_hook=pairs, parse_constant=reject)
    if not isinstance(obj, dict):
        raise ValueError("expected object")
    return obj


def day(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        raise ValueError("use YYYY-MM-DD")
    return dt.date.fromisoformat(value)


def check_deadline(deadline):
    if time.monotonic() > deadline:
        raise TimeoutError()


def columns(q, options=FIELDS, default=("hr", "W", "spm", "gct")):
    cols = q.get("cols", list(default))
    if (
        not isinstance(cols, list)
        or len(cols) > len(options)
        or len(set(cols)) != len(cols)
        or any(k not in options for k in cols)
    ):
        raise ValueError("bad metrics")
    return cols


def describe(values, stats):
    if not values:
        return {"n": 0}
    cuts = statistics.quantiles(values, n=4, method="inclusive") if len(values) > 1 else values * 3
    numbers = dict(
        mean=statistics.fmean(values),
        median=cuts[1],
        p25=cuts[0],
        p75=cuts[2],
        min=min(values),
        max=max(values),
    )
    return dict(n=len(values), **{k: round(numbers[k], 3) for k in stats})


def metadata(c, first, end, limit=None):
    sql = """SELECT meta FROM runs WHERE json_extract(meta,'$.date') BETWEEN ? AND ?
             ORDER BY cast(id AS INTEGER) DESC,id DESC"""
    args = [str(first), str(end)]
    if limit is not None:
        sql += " LIMIT ?"
        args.append(limit)
    return [json.loads(row[0]) for row in c.execute(sql, args)]


def week(c, q, end):
    days = integer(q.get("days", 7), 1, 366)
    calendar = q.get("calendar", False)
    if type(calendar) is not bool or (calendar and "days" in q):
        raise ValueError()
    first = end - dt.timedelta(days=end.weekday() if calendar else days - 1)
    runs = metadata(c, first, end)
    totals = {
        k: num(sum(m[k] for m in runs)) if runs and all(m.get(k) is not None for m in runs) else None
        for k in ("m", "gain", "loss", "elapsed", "timer")
    }
    status = coverage(c, first, end)
    return dict(
        end=str(end),
        days=(end - first).days + 1,
        n=len(runs),
        run_days=len({m["date"] for m in runs}),
        mode="Monday through date" if calendar else "rolling",
        indexed_totals=totals,
        units={"m": "m", "gain": "m", "loss": "m", "elapsed": "s", "timer": "s"},
        **status,
        **totals,
    )


def capabilities():
    return dict(
        version=VERSION,
        decoder=DECODER,
        operations=sorted(OPS),
        metrics=FIELDS,
        filters=FIELDS + DERIVED,
        stats=STATS,
        units=UNITS,
        timezone=TZ.key,
        limits=dict(
            request_bytes=MAX_REQUEST,
            answer_bytes=MAX_ANSWER,
            compare=4,
            aggregate_runs=400,
            samples=60,
            reps=8,
            laps=12,
        ),
        coverage="FIT index only unless a Chronicle source is named. Missing is unknown.",
        notes=[
            "Times are elapsed seconds. Use an exact date or id for single runs.",
            "Window means require every second. Grade is approximate endpoint rise over distance.",
            "W_per_bpm divides means. Transient efforts do not measure economy.",
        ],
    )


def query(c, q, *, context=None, deadline=None, nested=False):
    from .analysis import analyze, history, load_summary, matched
    from .discovery import discover
    from .reports import brief, hill_history, peak
    from .trends import aggregate, progress

    if deadline is None:
        deadline = time.monotonic() + 8
    check_deadline(deadline)
    if not isinstance(q, dict):
        raise ValueError()
    op = q.get("op")
    if op not in OPS or set(q) - OPS[op] - {"op"} or (nested and op == "compare"):
        raise ValueError("unsupported operation or field")
    if op == "exercises":
        from chronicle.strength import exercises
        return exercises(q)
    if op == "capabilities":
        return discover(c, q, context)
    if op == "compare":
        parts = q["queries"]
        if not isinstance(parts, list) or not 1 <= len(parts) <= 4:
            raise ValueError()
        return [query(c, p, context=context, deadline=deadline, nested=True) for p in parts]
    today = dt.datetime.now(TZ).date()
    end = day(q["date"]) if "date" in q else today
    if op == "brief":
        return brief(c, q, end, context, deadline)
    if op == "progress":
        return progress(c, q, end, deadline)
    if op == "hill_history":
        return hill_history(c, q, end, deadline)
    if op == "peak":
        return peak(c, q, end, deadline)
    if op in ("dashboard", "timeline", "plan", "workouts", "training", "paces", "equivalent"):
        if context is None:
            return {"error": "requires Chronicle API context"}
        return context(op, q, end)
    if op == "recent":
        result = metadata(
            c, dt.date.min, end if "date" in q else dt.date.max, integer(q.get("limit", 5), 1, 15)
        )
        return result or {"error": "no indexed runs through date"}
    if op == "week":
        return week(c, q, end)
    if op in ("aggregate", "coverage"):
        first = day(q["since"])
        if first > end or "date" not in q:
            raise ValueError()
        status = coverage(c, first, end)
        if op == "coverage":
            status["indexed_runs"] = c.execute(
                "SELECT count(*) FROM runs WHERE json_extract(meta,'$.date') BETWEEN ? AND ?",
                (str(first), str(end)),
            ).fetchone()[0]
            status["review_required"] = c.execute(
                "SELECT count(*) FROM imports WHERE status='review'"
            ).fetchone()[0]
            status["duplicates"] = c.execute(
                "SELECT count(*)-count(DISTINCT digest) FROM imports WHERE status='ok'"
            ).fetchone()[0]
            status["excluded"] = c.execute(
                "SELECT count(*) FROM inventory WHERE status='excluded' AND day BETWEEN ? AND ?",
                (str(first), str(end)),
            ).fetchone()[0]
            if context:
                status["dashboard"] = context(
                    "reconcile", {"first": first, "runs": metadata(c, first, end)}, end
                )
            return status
        return {**status, **aggregate(c, q, metadata(c, first, end, 401), deadline)}
    if op == "load":
        return load_summary(c, q, end, context, deadline)
    if op == "history":
        return history(c, q, end, deadline)
    if op == "matched":
        return matched(c, q, deadline)

    cols = columns(q)
    if "id" in q:
        if type(q["id"]) not in (int, str) or not re.fullmatch(r"\d{1,12}(-\d{1,20})?", str(q["id"])):
            raise ValueError()
        row = c.execute("SELECT meta FROM runs WHERE id=?", (str(q["id"]),)).fetchone()
        ms = [json.loads(row[0])] if row else []
        if ms and "date" in q and ms[0]["date"] != str(end):
            ms = []
    elif "date" in q:
        ms = metadata(c, end, end, 11)
    else:
        ms = metadata(c, dt.date.min, dt.date.max, 1)
    if not ms:
        return {"error": "run not indexed"}
    if len(ms) > 1:
        return {"error": "choose id", "ids": [m["id"] for m in ms[:10]]}
    meta = ms[0]
    data = load(c, meta["id"])
    last = data["r"][-1]["t"]
    a = integer(q.get("a", 0), 0, last)
    b = integer(q.get("b", last), a, last)
    unit_cols = cols + ["t", "s", "m", "z"]
    if op not in ("fields", "samples", "laps", "gap", "treadmill"):
        unit_cols += ["dz", "grade_pct", "pace_s_mi", "W_per_bpm", "m_per_beat"]
    if op in ("reps", "hills", "fitness", "track", "treadmill", "curve"):
        unit_cols += ["hr", "W", "speed"]
    if op == "hills":
        unit_cols += ["balance", "spm", "gct"]
    if op == "track":
        unit_cols += ["spm", "gct", "step"]
    info = dict(
        id=meta["id"],
        date=meta["date"],
        op=op,
        source="Garmin FIT",
        flags=meta.get("flags", []),
        units={k: UNITS[k] for k in unit_cols},
    )
    if op == "window":
        if a == b:
            raise ValueError()
        result = summarize(data, a, b, cols)
    elif op == "mile":
        result = mile(data, a, b, cols)
    elif op == "samples":
        if b - a > 59:
            raise ValueError()
        keys = ["t", "m", "z"] + cols
        result = [keys] + [[x.get(k) for k in keys] for x in cut(data, a, b)]
        info["expected_rows"] = b - a + 1
        info["stop_seconds"] = sorted(t for t in _stopped(data) if a <= t <= b)[:60]
    elif op == "laps":
        i = integer(q.get("offset", 0), 0, 9999)
        result = []
        for lap in data["laps"][i : i + integer(q.get("limit", 8), 1, 12)]:
            part = summarize(data, lap["t"], round(lap["t"] + (lap["s"] or 0)), cols)
            result.append(
                {
                    **lap,
                    "continuous": part.get("continuous", False),
                    "missing": part.get("missing", {}),
                    "quality": part.get("quality"),
                    **{k: part.get(k) for k in cols},
                }
            )
    elif op == "curve":
        key = q.get("by", "W")
        seconds = q.get("seconds", [5, 20, 60, 180, 300])
        if key not in ("m", "W") or not isinstance(seconds, list) or not 1 <= len(seconds) <= 10:
            raise ValueError()
        result = []
        for s in seconds:
            check_deadline(deadline)
            result.append(
                best(
                    data,
                    a,
                    b,
                    integer(s, 1, 86400),
                    key,
                    list(dict.fromkeys(cols + (["W"] if key == "W" else []))),
                )
            )
    elif op == "reps":
        if type(q.get("sensitivity", False)) is not bool:
            raise ValueError()
        result = reps(data, q, cols)
        info["selection"] = "elapsed starts" if "starts" in q else "duration-matched laps, verify work"
    elif op == "fields":
        result = {"samples": len(data["r"]), "decoder": DECODER, "channels": {}}
        for k in FIELDS + ["m", "z"]:
            count = sum(r.get(k) is not None for r in data["r"])
            result["channels"][k] = {
                "unit": UNITS[k],
                "valid": count,
                "fraction": round(count / len(data["r"]), 3),
                **({} if count else {"reason": "absent in decoded records"}),
            }
        result["recorded_gap"] = data.get("garmin_gap_speed") is not None
    else:
        result = analyze(c, q, meta, data, a, b, cols)
    return {**info, "result": result}


def answer(c, q, *, context=None):
    try:
        if len(compact(q).encode()) > MAX_REQUEST:
            return {"error": "request too large"}
        data = query(c, q, context=context)
        if len(compact(data).encode()) > MAX_ANSWER:
            return {"error": "narrow query"}
        return data
    except TimeoutError:
        return {"error": "query time limit, narrow the range"}
    except (KeyError, ValueError, TypeError, AttributeError, OverflowError, RecursionError, IndexError):
        return {"error": "invalid request or unavailable range"}


if __name__ == "__main__":
    import argparse
    import os
    from pathlib import Path

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", help="JSON query or ingest")
    parser.add_argument("paths", nargs="*", type=Path)
    args = parser.parse_args()
    path = Path(os.getenv("DB") or Path(os.getenv("STATE_DIR", "state")) / "coach" / "coach.db")
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(db(path)) as conn:
        if args.command == "ingest":
            for file in args.paths:
                print(compact(ingest(conn, file)))
        else:
            print(compact(answer(conn, strict_json(args.command))))
