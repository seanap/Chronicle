"""Worker-only export queue. No network operations on Chronicle's activity path."""

import datetime as dt
import hashlib
import json
import logging
import math
import os
import sqlite3
import tempfile
import threading
import time
from contextlib import closing
from pathlib import Path
from uuid import uuid4

from .fit import MAX_BYTES, TZ, fingerprint, original, parse

LOG = logging.getLogger(__name__)
QUEUE = "coach-export.sqlite3"
RETRY_LIMIT = 6
DAY = dt.timedelta(days=1)
RUN_TYPES = {
    "running",
    "trail_running",
    "treadmill_running",
    "track_running",
    "indoor_running",
    "virtual_run",
    "ultra_run",
    "ultra_running",
    "street_running",
}


def queue(root):
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    conn = sqlite3.connect(root / QUEUE, timeout=0.2)
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS exports (
            gid TEXT PRIMARY KEY, day TEXT NOT NULL, spec TEXT NOT NULL,
            status TEXT NOT NULL, attempts INTEGER DEFAULT 0, retry INTEGER DEFAULT 0,
            reason TEXT, filename TEXT, digest TEXT, checked INTEGER DEFAULT 0,
            priority INTEGER DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS days (day TEXT PRIMARY KEY, checked INTEGER);
        CREATE TABLE IF NOT EXISTS schedule (name TEXT PRIMARY KEY, value TEXT);
        CREATE INDEX IF NOT EXISTS due ON exports(status,retry);
    """)
    return conn


def _number(value):
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError("invalid measurement")
    value = float(value)
    if value < 0 or not math.isfinite(value):
        raise ValueError("invalid measurement")
    return value


def source(activity):
    """Normalize only matching fields. Discard names, notes, positions and account data."""
    gid = str(activity["activityId"])
    if not gid.isascii() or not gid.isdigit() or not 0 < int(gid) < 2**63:
        raise ValueError("invalid id")
    kind = (activity.get("activityType") or activity.get("activityTypeDTO") or {}).get("typeKey")
    if not isinstance(kind, str) or not kind or len(kind) > 64:
        raise ValueError("invalid sport")
    kind = kind.lower()
    stamp = dt.datetime.fromisoformat(activity["startTimeGMT"].replace("Z", "+00:00"))
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=dt.timezone.utc)
    stamp = stamp.astimezone(dt.timezone.utc)
    local = stamp.astimezone(TZ)
    if activity.get("startTimeLocal"):
        wall = dt.datetime.fromisoformat(activity["startTimeLocal"]).replace(tzinfo=None)
        offset = round((wall - stamp.replace(tzinfo=None)).total_seconds() / 60)
        if abs(offset) > 14 * 60:
            raise ValueError("invalid local time")
        local = stamp.astimezone(dt.timezone(dt.timedelta(minutes=offset)))
    running = kind in RUN_TYPES or kind.endswith("_running")
    return dict(
        gid=gid,
        sport=kind,
        running=running,
        utc=stamp.isoformat(),
        local=local.isoformat(),
        day=str(local.date()),
        m=_number(activity.get("distance")),
        elapsed=_number(activity.get("elapsedDuration")),
        timer=_number(activity.get("duration")),
        device=fingerprint(activity.get("deviceId")),
        serial=fingerprint(activity.get("serialNumber")),
        product=int(activity["productId"]) if str(activity.get("productId")).isdigit() else None,
        updated=str(activity.get("lastUpdated") or activity.get("lastUpdateDate") or "")[:40],
        gap_speed=_number(activity.get("avgGradeAdjustedSpeed")),
    )


def validate(spec, meta, data):
    """Never equate Garmin account deviceId and a FIT unit serial number."""
    if (
        not spec["running"]
        or abs(
            (
                dt.datetime.fromisoformat(meta["utc"]) - dt.datetime.fromisoformat(spec["utc"])
            ).total_seconds()
        )
        > 3
    ):
        raise ValueError("sport or start mismatch")
    if "treadmill" in spec["sport"] and not data["indoor"]:
        raise ValueError("indoor mismatch")
    for key, tolerance in (("m", 10), ("elapsed", 3), ("timer", 3)):
        expected, actual = spec[key], meta[key]
        if (
            expected is not None
            and actual is not None
            and abs(actual - expected) > max(tolerance, 0.01 * expected)
        ):
            raise ValueError("activity totals mismatch")
    compared = False
    for key in ("serial", "product"):
        if spec[key] is not None and data["device"][key] is not None:
            if spec[key] != data["device"][key]:
                raise ValueError("device mismatch")
            compared = True
    flags = meta["flags"]
    if not compared:
        flags.append("device_unverified")
    if any(spec[k] is None or meta[k] is None for k in ("elapsed", "m")):
        flags.append("partial_source")
    if spec["local"] != meta["start"]:
        meta.update(start=spec["local"], date=spec["day"], timezone="Garmin local offset")
    data["source_device"] = spec["device"]
    data["garmin_gap_speed"] = spec["gap_speed"]


def enqueue(conn, spec, priority=0):
    previous = conn.execute("SELECT * FROM exports WHERE gid=?", (spec["gid"],)).fetchone()
    if previous and previous["status"] != "removed":
        if priority:
            # Matching can return fewer fields than the inventory. Keep richer data.
            old = json.loads(previous["spec"])
            for key in ("device", "serial", "product", "updated", "gap_speed", "elapsed", "m", "timer"):
                if spec[key] in ("", None):
                    spec[key] = old[key]
        if spec == json.loads(previous["spec"]):
            if priority and not previous["priority"]:
                conn.execute("UPDATE exports SET priority=1 WHERE gid=?", (spec["gid"],))
            return
    status = "pending" if spec["running"] else "excluded"
    conn.execute(
        """INSERT OR REPLACE INTO exports(gid,day,spec,status,priority)
                    VALUES(?,?,?,?,?)""",
        (spec["gid"], spec["day"], json.dumps(spec), status, priority),
    )


def export_run(client, activity, *, root):
    if not root or client is None or not isinstance(activity, dict):
        return
    try:
        spec = source(activity)
        with closing(queue(Path(root))) as conn, conn:
            enqueue(conn, spec, priority=1)
    except Exception as exc:
        LOG.warning("Coach enqueue deferred to reconciliation (%s)", type(exc).__name__)


def _get(conn, key, default=""):
    row = conn.execute("SELECT value FROM schedule WHERE name=?", (key,)).fetchone()
    return row[0] if row else default


def _set(conn, key, value):
    conn.execute("INSERT OR REPLACE INTO schedule VALUES(?,?)", (key, str(value)))


def reconcile(conn, client, first, last, now):
    """Commit a whole independent inventory slice, or retain the previous watermark."""
    if not first <= last < first + 7 * DAY:
        raise ValueError("inventory slice must be 1-7 days")
    items = []
    for start in (0, 20, 40, 60, 80, 100):
        page = client.connectapi(
            client.garmin_connect_activities,
            params={
                "startDate": str(first),
                "endDate": str(last),
                "start": str(start),
                "limit": "20",
                "sortOrder": "asc",
            },
        )
        if not isinstance(page, list) or len(page) > 20:
            raise ValueError("incomplete page")
        if not page:
            break
        if start == 100:
            raise ValueError("inventory page budget exceeded")
        items.extend(source(row) for row in page)
    gids = {row["gid"] for row in items}
    if len(gids) != len(items) or any(not str(first) <= row["day"] <= str(last) for row in items):
        raise ValueError("ambiguous inventory")
    with conn:
        for row in items:
            enqueue(conn, row)
        for row in conn.execute(
            "SELECT gid FROM exports WHERE day BETWEEN ? AND ?", (str(first), str(last))
        ).fetchall():
            if row["gid"] not in gids:
                conn.execute(
                    "UPDATE exports SET status='removed',reason='source_removed' WHERE gid=?",
                    (row["gid"],),
                )
        for i in range((last - first).days + 1):
            conn.execute("INSERT OR REPLACE INTO days VALUES(?,?)", (str(first + DAY * i), now))
        _set(conn, "inventory_success", now)


def _publish(root, blob, gid, digest):
    name = f"garmin-{gid}-{digest}.zip" if blob.startswith(b"PK") else f"garmin-{gid}-{digest}.fit"
    with tempfile.NamedTemporaryFile(dir=root, delete=False, suffix=".part") as fp:
        tmp = Path(fp.name)
        try:
            fp.write(blob)
            fp.flush()
            os.fsync(fp.fileno())
        except BaseException:
            fp.close()
            tmp.unlink(missing_ok=True)
            raise
    try:
        tmp.replace(root / name)
    finally:
        tmp.unlink(missing_ok=True)
    return name


def _rate_limited(exc):
    return (
        type(exc).__name__ == "GarminConnectTooManyRequestsError"
        or getattr(getattr(exc, "response", None), "status_code", None) == 429
    )


def download(conn, client, root, row, now):
    """A content-addressed original is durable before its DB reference becomes visible."""
    spec = json.loads(row["spec"])
    try:
        blob = client.download_activity(row["gid"], dl_fmt=client.ActivityDownloadFormat.ORIGINAL)
        fit = original(blob)
        meta, data = parse(fit)
        validate(spec, meta, data)
        digest = hashlib.sha256(fit).hexdigest()
        name = _publish(root, blob, row["gid"], digest)
    except Exception as exc:
        attempts = row["attempts"] + 1
        limited = _rate_limited(exc)
        reason = (
            "rate_limit"
            if limited
            else "mismatch_or_invalid"
            if isinstance(exc, ValueError)
            else "download"
        )
        retry = now + (3600 if limited else min(21600, 60 * 2 ** min(attempts, 8)))
        with conn:
            if limited:
                _set(conn, "blocked_until", retry)
            conn.execute(
                """UPDATE exports SET status=?,attempts=?,retry=?,reason=?
                            WHERE gid=? AND spec=? AND status='pending'""",
                (
                    "quarantine" if attempts >= RETRY_LIMIT else "pending",
                    attempts,
                    retry,
                    reason,
                    row["gid"],
                    row["spec"],
                ),
            )
        LOG.warning("Coach download deferred (%s)", reason)
        return False
    with conn:
        conn.execute(
            """UPDATE exports SET status='ready',filename=?,digest=?,attempts=0,
                        reason=NULL,retry=0,checked=? WHERE gid=? AND spec=? AND status='pending'""",
            (name, digest, now, row["gid"], row["spec"]),
        )
    return True


def audit_files(conn, root, now):
    for row in conn.execute(
        """SELECT * FROM exports WHERE status='ready' AND checked<=?
                               ORDER BY checked LIMIT 16""",
        (now - 86400,),
    ).fetchall():
        path = root / row["filename"]
        try:
            valid = (
                not path.is_symlink()
                and path.is_file()
                and path.stat().st_size <= MAX_BYTES
                and hashlib.sha256(original(path.read_bytes())).hexdigest() == row["digest"]
            )
        except Exception:
            valid = False
        with conn:
            conn.execute(
                "UPDATE exports SET checked=?,status=? WHERE gid=? AND digest=? AND status='ready'",
                (now, "ready" if valid else "pending", row["gid"], row["digest"]),
            )


def tick(conn, root, get_client, *, now=None, since=None):
    now = int(time.time()) if now is None else now
    if int(_get(conn, "blocked_until", "0")) > now:
        return
    today = dt.datetime.fromtimestamp(now, TZ).date()
    if since is None:
        since = dt.date.fromisoformat(os.getenv("COACH_BACKFILL_SINCE") or str(today - 41 * DAY))
    if since > today:
        raise ValueError("future backfill start")
    audit_files(conn, root, now)
    if int(_get(conn, "next_inventory", "0")) <= now:
        cursor = dt.date.fromisoformat(_get(conn, "cursor", str(today - 7 * DAY)))
        recent = _get(conn, "recent") != str(today) or int(_get(conn, "refresh_recent", "0")) <= now
        last = today if recent else min(cursor, today - 7 * DAY)
        if last < since and not recent:
            last = today - 7 * DAY
        if not recent:
            # Resume a backfill, then walk only days not checked in the last week.
            fresh = {
                dt.date.fromisoformat(r[0])
                for r in conn.execute(
                    "SELECT day FROM days WHERE day BETWEEN ? AND ? AND checked>?",
                    (str(since), str(last), now - 7 * 86400),
                )
            }
            while last >= since and last in fresh:
                last -= DAY
        first = max(since, last - 6 * DAY)
        if first <= last:
            try:
                reconcile(conn, get_client(), first, last, now)
            except Exception as exc:
                with conn:
                    _set(conn, "next_inventory", now + 900)
                    _set(conn, "inventory_error", now)
                    if _rate_limited(exc):
                        _set(conn, "blocked_until", now + 3600)
                LOG.warning("Coach inventory deferred (%s)", type(exc).__name__)
                if _rate_limited(exc):
                    return
            else:
                with conn:
                    if recent:
                        _set(conn, "recent", today)
                        _set(conn, "refresh_recent", now + 6 * 3600)
                    else:
                        _set(conn, "cursor", first - DAY)
                    _set(conn, "next_inventory", now + (21600 if first == since else 300))
        else:
            with conn:
                _set(conn, "cursor", today - 7 * DAY)
                _set(
                    conn,
                    "next_inventory",
                    min(now + 21600, int(_get(conn, "refresh_recent", now + 21600))),
                )
    for row in conn.execute(
        """SELECT * FROM exports WHERE status='pending' AND retry<=?
                               ORDER BY priority DESC,day DESC,gid LIMIT 3""",
        (now,),
    ).fetchall():
        if not download(conn, get_client(), root, row, now):
            break


_available = None
_guard = threading.Lock()


def offer_client(client):
    global _available
    with _guard:
        _available = client


def _periodic(settings, root, job, task):
    from chronicle.storage import acquire_runtime_lock, release_runtime_lock

    owner = uuid4().hex
    while True:
        try:
            root.mkdir(mode=0o700, parents=True, exist_ok=True)
            if acquire_runtime_lock(settings.processed_log_file, job, owner, 900):
                try:
                    task()
                finally:
                    release_runtime_lock(settings.processed_log_file, job, owner)
        except Exception as exc:
            LOG.warning("%s deferred (%s)", job, type(exc).__name__)
        time.sleep(60)


def _main(settings, root):
    global _available
    from chronicle.activity_pipeline import _get_garmin_client
    from chronicle.coach_actions import process_pending

    client = None

    def get_client():
        nonlocal client
        if client is None:
            # For historical sync before the first match, use Chronicle's
            # normal factory, credentials, token cache and login cooldown.
            client = _get_garmin_client(settings)
        if client is None:
            raise RuntimeError("Chronicle Garmin unavailable")
        return client

    def export():
        global _available
        nonlocal client
        with _guard:
            if _available is not None:
                client, _available = _available, None
        try:
            with closing(queue(root)) as conn:
                now = int(time.time())
                if int(_get(conn, "blocked_until", "0")) > now:
                    return
                if settings.enable_coach_garmin_sync:
                    try:
                        process_pending(settings, get_client)
                    except Exception as exc:
                        LOG.warning("Coach delivery deferred (%s)", type(exc).__name__)
                        if _rate_limited(exc):
                            with conn:
                                _set(conn, "blocked_until", now + 3600)
                            return
                tick(conn, root, get_client, now=now)
                if int(_get(conn, "inventory_error", "0")) == now:
                    client = None
        except Exception:
            client = None
            raise

    _periodic(settings, root, "coach.export", export)


def start_exporter(settings):
    from .store import db, scan

    root = settings.state_dir / "coach" / "inbox"

    def index():
        with closing(db(root.parent / "coach.db")) as conn:
            scan(conn, root)

    threading.Thread(
        target=_periodic, args=(settings, root, "coach.index", index), daemon=True, name="coach-index"
    ).start()
    if settings.enable_garmin:
        threading.Thread(target=_main, args=(settings, root), daemon=True, name="coach-export").start()
