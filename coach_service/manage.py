"""Local owner commands. No provider connections and no HTTP write path to this module."""

import argparse
import datetime as dt
import json
import math
import re
import sqlite3
import statistics
from contextlib import closing, contextmanager
from pathlib import Path
from uuid import uuid4

from . import garmin_hook as hook
from . import store
from .engine import day, strict_json
from .metrics import integer


def _number(value, lo, hi):
    if type(value) not in (int, float) or not math.isfinite(value) or not lo <= value <= hi:
        raise ValueError("measurement outside the accepted range")
    return value


def _file(path):
    with Path(path).open("rb") as f:
        return strict_json(f.read(8193), limit=8192)


def annotate(c, run_id, details):
    """Replace a complete set of typed observations. Never accept free-form notes."""
    if not c.execute("SELECT 1 FROM runs WHERE id=?", (run_id,)).fetchone():
        raise ValueError("unknown activity")
    data = store.load(c, run_id)
    last = data["r"][-1]["t"]
    numeric = {
        "wind_mps": (0, 100),
        "dewpoint_c": (-90, 60),
        "temperature_c": (-90, 70),
        "calibrated_m": (1, 500000),
        "rpe": (0, 10),
    }
    if not isinstance(details, dict) or set(details) - set(numeric) - {
        "shoe",
        "sensor",
        "surface",
        "belt",
        "track",
    }:
        raise ValueError("unknown observation")
    for key in set(details) & set(numeric):
        _number(details[key], *numeric[key])
    for key in ("shoe", "sensor"):
        if key in details and (
            not isinstance(details[key], str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,32}", details[key])
        ):
            raise ValueError("use a short local identifier")
    if "surface" in details and details["surface"] not in (
        "road",
        "track",
        "trail",
        "grass",
        "treadmill",
        "mixed",
    ):
        raise ValueError("unknown surface")
    if "track" in details:
        track = details["track"]
        if (
            data["indoor"]
            or not isinstance(track, dict)
            or set(track) - {"lane", "marks_s", "planned_rest_s", "actual_rest_s"}
        ):
            raise ValueError("invalid track observation")
        integer(track.get("lane"), 1, 12)
        marks = track.get("marks_s")
        if not isinstance(marks, list) or len(marks) != 8:
            raise ValueError("expected eight track times")
        for t in marks:
            _number(t, 0, last)
        if any(round(y) <= round(x) for x, y in zip(marks, marks[1:])):
            raise ValueError("marks must be in elapsed time order")
        for key in ("planned_rest_s", "actual_rest_s"):
            if key in track:
                _number(track[key], 0, 86400)
    if "belt" in details or "calibrated_m" in details:
        if not data["indoor"]:
            raise ValueError("indoor run required")
        blocks = details.get("belt")
        if not isinstance(blocks, list) or not 1 <= len(blocks) <= 24:
            raise ValueError("1-24 belt intervals required")
        previous = 0
        for part in blocks:
            if not isinstance(part, list) or len(part) != 4:
                raise ValueError("expected start, end, speed, incline")
            start, end, speed, grade = part
            integer(start, previous, last - 1)
            integer(end, start + 1, last)
            _number(speed, 0, 12)
            _number(grade, -30, 50)
            previous = end
    with c:
        if details:
            c.execute("INSERT OR REPLACE INTO annotations VALUES(?,?)", (run_id, store.compact(details)))
        else:
            c.execute("DELETE FROM annotations WHERE id=?", (run_id,))
        store.changed(c)
    return {"id": run_id, "saved_fields": sorted(details)}


def diary(state, date, details=None):
    """Optional local measurements live outside the read-only transport's mount."""
    when = day(date)
    allowed = {"sleep_h": (0, 24), "resting_hr": (1, 255), "hrv_ms": (0, 1000)}
    for area in ("patellar", "lateral"):
        for timing in ("before", "during", "next_morning"):
            allowed[area + "_" + timing] = (0, 10)
    if details is not None:
        if not isinstance(details, dict) or set(details) - set(allowed) - {"swelling"}:
            raise ValueError("unknown recovery field")
        if "swelling" in details and type(details["swelling"]) is not bool:
            raise ValueError("swelling must be boolean")
        for key in set(details) & set(allowed):
            _number(details[key], *allowed[key])
    private = state / "coach-private"
    private.mkdir(mode=0o700, parents=True, exist_ok=True)
    with closing(sqlite3.connect(private / "observations.db")) as conn, conn:
        conn.execute("CREATE TABLE IF NOT EXISTS diary(day TEXT PRIMARY KEY,details TEXT)")
        if details:
            conn.execute("INSERT OR REPLACE INTO diary VALUES(?,?)", (date, store.compact(details)))
        elif details is not None:
            conn.execute("DELETE FROM diary WHERE day=?", (date,))
        rows = {
            d: json.loads(x)
            for d, x in conn.execute(
                "SELECT day,details FROM diary WHERE day BETWEEN ? AND ?",
                (str(when - dt.timedelta(days=28)), date),
            )
        }
    today = rows.pop(date, None)
    baseline = {}
    for key in ("sleep_h", "resting_hr", "hrv_ms"):
        values = [row[key] for row in rows.values() if key in row]
        baseline[key] = {"n": len(values), "median": statistics.median(values) if values else None}
    return dict(date=date, observations=today, prior_28_days=baseline)


def inspect_queue(c, root, limit=50):
    files = [
        dict(
            file=Path(path).name,
            status=status,
            reason=reason,
            attempts=attempts,
            retry_utc=store.utc(retry) if status == "retry" else None,
            previous=previous,
            candidate=candidate,
        )
        for path, status, reason, attempts, retry, previous, candidate in c.execute(
            """SELECT path,status,reason,attempts,retry,previous,candidate FROM imports
              WHERE status IN ('quarantine','retry','review') ORDER BY updated DESC LIMIT ?""",
            (limit,),
        )
    ]
    out = dict(
        indexed=c.execute("SELECT count(*) FROM runs").fetchone()[0],
        last_scan=store.utc(int(store.setting(c, "last_scan", 0))),
        last_inventory=store.utc(int(store.setting(c, "inventory_success", 0))),
        last_inventory_failure=store.utc(int(store.setting(c, "inventory_error", 0))),
        revision=store.setting(c, "revision", "0"),
        imports=dict(c.execute("SELECT status,count(*) FROM imports GROUP BY status")),
        issues=files,
    )
    if (root / hook.QUEUE).is_file():
        with closing(hook.queue(root)) as q:
            out["downloads"] = dict(q.execute("SELECT status,count(*) FROM exports GROUP BY status"))
            out["deferred"] = [
                dict(
                    gid=gid,
                    status=s,
                    reason=r,
                    attempts=n,
                    retry_utc=store.utc(t) if s == "pending" else None,
                )
                for gid, s, r, n, t in q.execute(
                    """SELECT gid,status,reason,attempts,retry FROM exports
                   WHERE attempts>0 AND status IN ('pending','quarantine') ORDER BY retry LIMIT ?""",
                    (limit,),
                )
            ]
            out["blocked_until"] = store.utc(int(hook._get(q, "blocked_until", 0)))
    return out


def _target(root, filename):
    path = root / filename
    if (
        Path(filename).name != filename
        or path.is_symlink()
        or path.resolve().parent != root.resolve()
        or not path.is_file()
    ):
        raise ValueError("expected one existing inbox file name")
    return path.resolve()


def retry(c, root, *, filename=None, gid=None):
    if gid is not None:
        with closing(hook.queue(root)) as q, q:
            n = q.execute(
                """UPDATE exports SET status='pending',attempts=0,retry=0,reason=NULL
                         WHERE gid=? AND status IN ('quarantine','pending') AND attempts>0""",
                (gid,),
            ).rowcount
    else:
        path = _target(root, filename)
        with c:
            n = c.execute(
                """UPDATE imports SET status='retry',attempts=0,retry=0
                         WHERE path=? AND status IN ('quarantine','retry')""",
                (str(path),),
            ).rowcount
    if n != 1:
        raise ValueError("no matching failed import or download")
    return {"retry_scheduled": True}


def approve(c, root, filename, previous, candidate):
    path = _target(root, filename)
    store._inventory(c, root)
    record = c.execute(
        """SELECT previous,candidate,stamp FROM imports WHERE path=? AND status='review'""", (str(path),)
    ).fetchone()
    if not previous or not candidate or record != (previous, candidate, store.stamp(path)):
        raise ValueError("review is missing or stale")
    source = c.execute(
        "SELECT spec,digest FROM inventory WHERE filename=? AND status='ready'", (filename,)
    ).fetchone()
    if filename.startswith("garmin-") and not source:
        raise ValueError("download no longer current")
    spec, digest = (json.loads(source[0]), source[1]) if source else (None, None)
    meta = store.ingest(c, path, spec=spec, expected=digest, approve=(previous, candidate))
    return {"approved": meta["id"]}


@contextmanager
def _exclusive(settings):
    from chronicle import storage

    key = "coach.index"
    owner = uuid4().hex
    if not storage.acquire_runtime_lock(settings.processed_log_file, key, owner, 900):
        raise RuntimeError("index busy, retry after scan")
    try:
        yield
    finally:
        storage.release_runtime_lock(settings.processed_log_file, key, owner)


def main(argv=None):
    from chronicle.config import Settings

    parser = argparse.ArgumentParser(description=__doc__)
    cmd = parser.add_subparsers(dest="command", required=True)
    cmd.add_parser("scan")
    status = cmd.add_parser("status")
    status.add_argument("--limit", type=int, default=50)
    failure = cmd.add_parser("retry").add_mutually_exclusive_group(required=True)
    failure.add_argument("--file")
    failure.add_argument("--gid")
    correction = cmd.add_parser("approve")
    for name in ("file", "previous", "candidate"):
        correction.add_argument(name)
    notes = cmd.add_parser("annotate")
    notes.add_argument("id")
    notes.add_argument("json")
    recovery = cmd.add_parser("recovery")
    recovery.add_argument("date")
    recovery.add_argument("--json")
    args = parser.parse_args(argv)
    settings = Settings.from_env()
    state = settings.state_dir
    if args.command == "recovery":
        print(store.compact(diary(state, args.date, _file(args.json) if args.json else None)))
        return
    root = state / "coach" / "inbox"
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with _exclusive(settings), closing(store.db(root.parent / "coach.db")) as c:
        if args.command == "status":
            result = inspect_queue(c, root, integer(args.limit, 1, 500))
        elif args.command == "scan":
            result = {"processed": store.scan(c, root)}
        elif args.command == "retry":
            result = retry(c, root, filename=args.file, gid=args.gid)
        elif args.command == "approve":
            result = approve(c, root, args.file, args.previous, args.candidate)
        else:
            result = annotate(c, args.id, _file(args.json))
        print(store.compact(result))


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, TypeError, OverflowError, RuntimeError, sqlite3.Error) as exc:
        raise SystemExit(
            f"Command failed ({type(exc).__name__}). Check inputs, status and worker access."
        ) from None
