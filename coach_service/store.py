"""Local index, provenance and reconciliation. Only the indexer writes workout data."""

import datetime as dt
import hashlib
import json
import sqlite3
import time
import zlib
from contextlib import closing
from pathlib import Path

from .fit import DECODER, MAX_BYTES, TZ, ExcludedSport, original, parse
from .garmin_hook import QUEUE, validate
from .metrics import ALGORITHM, personal_bests

VERSION = "0.4"
MAX_RETRIES = 6


def compact(obj):
    return json.dumps(obj, separators=(",", ":"), allow_nan=False, ensure_ascii=False)


def db(path):
    c = sqlite3.connect(path, timeout=12)
    # Optional transport mounts the index read-only. Rollback journaling allows
    # a cold reader without creating SQLite WAL/SHM files in that mount.
    c.execute("PRAGMA journal_mode=DELETE")
    c.executescript("""
        CREATE TABLE IF NOT EXISTS runs(id TEXT PRIMARY KEY,meta TEXT,data BLOB,hash TEXT UNIQUE);
        CREATE TABLE IF NOT EXISTS replies(rid TEXT PRIMARY KEY,digest TEXT,result TEXT,created INTEGER);
        CREATE TABLE IF NOT EXISTS imports(path TEXT PRIMARY KEY,stamp TEXT,status TEXT,attempts INTEGER,retry INTEGER);
        CREATE TABLE IF NOT EXISTS revisions(
            run_id TEXT,digest TEXT,decoder INTEGER,source_id TEXT,recorded INTEGER,action TEXT,
            PRIMARY KEY(run_id,digest,decoder,action));
        CREATE TABLE IF NOT EXISTS inventory(gid TEXT PRIMARY KEY,day TEXT,spec TEXT,status TEXT,
                                             filename TEXT,digest TEXT,reason TEXT);
        CREATE TABLE IF NOT EXISTS days(day TEXT PRIMARY KEY,checked INTEGER);
        CREATE TABLE IF NOT EXISTS settings(name TEXT PRIMARY KEY,value TEXT);
        CREATE TABLE IF NOT EXISTS expired(rid TEXT PRIMARY KEY,digest TEXT,expired INTEGER);
        CREATE TABLE IF NOT EXISTS cache(key TEXT PRIMARY KEY,result TEXT,created INTEGER);
        CREATE TABLE IF NOT EXISTS annotations(id TEXT PRIMARY KEY,details TEXT);
        CREATE TABLE IF NOT EXISTS originals(digest TEXT PRIMARY KEY,fit BLOB NOT NULL);
        CREATE INDEX IF NOT EXISTS by_day ON runs(json_extract(meta,'$.date'));
        CREATE INDEX IF NOT EXISTS by_source_day ON inventory(day);
    """)
    with c:
        # Upgrade the kit's original five-column import log and reply journal in place.
        for table, fields in {
            "imports": {
                "reason": "TEXT",
                "gid": "TEXT",
                "digest": "TEXT",
                "run_id": "TEXT",
                "decoder": "INTEGER",
                "updated": "INTEGER",
                "source_stamp": "TEXT",
                "activity_utc": "INTEGER",
                "candidate": "TEXT",
                "previous": "TEXT",
                "algorithm": "INTEGER",
            },
            "replies": {"expires": "INTEGER", "status": "TEXT", "snapshot": "TEXT"},
        }.items():
            present = {row[1] for row in c.execute(f"PRAGMA table_info({table})")}
            for name, kind in fields.items():
                if name not in present:
                    c.execute(f"ALTER TABLE {table} ADD COLUMN {name} {kind}")
        c.execute("CREATE INDEX IF NOT EXISTS by_digest ON imports(digest,status)")
        c.execute("CREATE INDEX IF NOT EXISTS by_gid ON imports(gid,status)")
        c.execute("CREATE INDEX IF NOT EXISTS revisions_by_gid ON revisions(source_id,action,recorded)")
        c.execute("UPDATE replies SET expires=created+604800 WHERE expires IS NULL")
    return c


def setting(c, key, fallback=None):
    row = c.execute("SELECT value FROM settings WHERE name=?", (key,)).fetchone()
    return row[0] if row else fallback


def set_value(c, key, value):
    c.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", (key, str(value)))


def changed(c):
    set_value(c, "revision", int(setting(c, "revision", 0)) + 1)


def stamp(path):
    info = path.stat()
    return f"{info.st_mtime_ns}:{info.st_size}"


def _inventory(c, root):
    file = root / QUEUE
    if not file.is_file():
        if setting(c, "inventory_stamp"):
            with c:
                set_value(c, "source_offline", 1)
        return
    if file.is_symlink():
        raise ValueError("invalid queue path")
    version = stamp(file)
    if setting(c, "inventory_stamp") == version and setting(c, "source_offline") == "0":
        return
    with closing(sqlite3.connect(file.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)) as q, q:
        q.execute("BEGIN")
        rows = q.execute("SELECT gid,day,spec,status,filename,digest,reason FROM exports").fetchall()
        days = q.execute("SELECT day,checked FROM days").fetchall()
        status = dict(q.execute("SELECT name,value FROM schedule"))
    with c:
        c.execute("DELETE FROM inventory")
        c.executemany("INSERT INTO inventory VALUES(?,?,?,?,?,?,?)", rows)
        c.execute("DELETE FROM days")
        c.executemany("INSERT INTO days VALUES(?,?)", days)
        set_value(c, "inventory_stamp", version)
        set_value(c, "source_offline", 0)
        for key in ("inventory_success", "inventory_error", "blocked_until"):
            set_value(c, key, status.get(key, 0))
        changed(c)


def _history(c, run_id, digest, gid, action):
    c.execute(
        "INSERT OR REPLACE INTO revisions VALUES(?,?,?,?,?,?)",
        (run_id, digest, DECODER, gid, int(time.time()), action),
    )


def _unlink(c, path, status, reason, now):
    """Withdraw the last reference from queries while retaining its provenance."""
    old = c.execute("SELECT run_id,digest,gid FROM imports WHERE path=?", (path,)).fetchone()
    c.execute("UPDATE imports SET status=?,reason=?,updated=? WHERE path=?", (status, reason, now, path))
    if old and old[0]:
        if not c.execute("SELECT 1 FROM imports WHERE digest=? AND status='ok'", (old[1],)).fetchone():
            c.execute("DELETE FROM runs WHERE id=? AND hash=?", old[:2])
            _history(c, *old, "withdrawn")
    changed(c)


class NeedsReview(ValueError):
    def __init__(self, message, previous=None, candidate=None):
        super().__init__(message)
        self.previous = previous
        self.candidate = candidate


def ingest(c, path, *, spec=None, expected=None, approve=None):
    path = Path(path)
    if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_BYTES:
        raise ValueError("invalid path or size")
    before = stamp(path)
    with path.open("rb") as fp:
        fit = original(fp.read(MAX_BYTES + 1))
    if stamp(path) != before:
        raise OSError("file changed during read")
    digest = hashlib.sha256(fit).hexdigest()
    if expected and digest != expected:
        raise ValueError("hash mismatch")
    manual = spec is None
    meta, data = parse(fit)
    if not spec:
        candidates = []
        for (raw,) in c.execute(
            "SELECT spec FROM inventory WHERE day BETWEEN ? AND ? AND status!='excluded'",
            (
                str(dt.date.fromisoformat(meta["date"]) - dt.timedelta(days=1)),
                str(dt.date.fromisoformat(meta["date"]) + dt.timedelta(days=1)),
            ),
        ):
            match = json.loads(raw)
            if (
                abs(
                    (
                        dt.datetime.fromisoformat(match["utc"]) - dt.datetime.fromisoformat(meta["utc"])
                    ).total_seconds()
                )
                <= 3
            ):
                candidates.append(match)
        if len(candidates) > 1:
            raise NeedsReview("ambiguous match")
        if candidates:
            spec = candidates[0]
    gid = spec["gid"] if spec else None
    if spec:
        validate(spec, meta, data)
        source = c.execute("SELECT status,digest FROM inventory WHERE gid=?", (gid,)).fetchone()
        if source and (source[0] == "removed" or (source[1] and digest != source[1])):
            raise NeedsReview("removed or revised source")
    now = int(time.time())
    key = str(path.resolve())
    prior = c.execute("SELECT digest,run_id FROM imports WHERE path=?", (key,)).fetchone()
    duplicate = c.execute("SELECT id FROM runs WHERE hash=?", (digest,)).fetchone()
    owners = set()
    if duplicate:
        meta["id"] = duplicate[0]
        owners = {
            row[0]
            for row in c.execute(
                "SELECT DISTINCT gid FROM imports WHERE digest=? AND gid IS NOT NULL AND status='ok'",
                (digest,),
            )
        }
        if gid and owners and gid not in owners:
            raise NeedsReview("duplicate source")
    existing = c.execute("SELECT hash FROM runs WHERE id=?", (meta["id"],)).fetchone()
    if existing and existing[0] != digest:
        owner = c.execute(
            "SELECT gid FROM imports WHERE digest=? AND status='ok' AND gid IS NOT NULL LIMIT 1",
            existing,
        ).fetchone()
        if owner and gid and owner[0] != gid:
            meta["id"] += "-" + gid
            existing = c.execute("SELECT hash FROM runs WHERE id=?", (meta["id"],)).fetchone()
    old_digest = existing[0] if existing else (prior[0] if prior else None)
    if gid and not old_digest:
        by_source = c.execute(
            """SELECT digest FROM revisions WHERE source_id=? AND action='indexed'
                               ORDER BY recorded DESC,rowid DESC LIMIT 1""",
            (gid,),
        ).fetchone()
        if by_source:
            old_digest = by_source[0]
    previous = c.execute(
        "SELECT digest FROM revisions WHERE run_id=? AND action='indexed' ORDER BY recorded DESC,rowid DESC LIMIT 1",
        (meta["id"],),
    ).fetchone()
    old_digest = old_digest or (previous[0] if previous else None)
    if old_digest and old_digest != digest and approve != (old_digest, digest):
        raise NeedsReview("changed run", old_digest, digest)
    if approve is not None and approve != (old_digest, digest):
        raise NeedsReview("stale approval")
    source_stamp = compact(spec) if spec else ""
    cache_key = f"{DECODER}:{ALGORITHM}:{digest}"
    scores = None
    if not c.execute("SELECT 1 FROM cache WHERE key=?", (cache_key,)).fetchone():
        scores = compact(personal_bests(data))
    with c:
        if prior and prior[0] != digest:
            _unlink(c, key, "replaced", "correction", now)
        if old_digest and old_digest != digest:
            c.execute(
                "UPDATE imports SET status='replaced',reason='correction' WHERE digest=?", (old_digest,)
            )
            c.execute("DELETE FROM runs WHERE hash=?", (old_digest,))
            _history(c, meta["id"], old_digest, gid, "superseded")
            c.execute("DELETE FROM annotations WHERE id=?", (meta["id"],))
            c.execute(
                "DELETE FROM annotations WHERE id IN (SELECT run_id FROM revisions WHERE digest=?)",
                (old_digest,),
            )
        if manual:
            # Managed downloads are immutable content-addressed originals in
            # the inbox. Preserve manual originals even after a file replacement.
            c.execute("INSERT OR IGNORE INTO originals VALUES(?,?)", (digest, fit))
        if scores is not None:
            c.execute("INSERT OR REPLACE INTO cache VALUES(?,?,?)", (cache_key, scores, now))
        if not duplicate or gid or not owners:
            c.execute(
                "INSERT OR REPLACE INTO runs VALUES(?,?,?,?)",
                (meta["id"], compact(meta), zlib.compress(compact(data).encode()), digest),
            )
        c.execute(
            """INSERT OR REPLACE INTO imports
                  (path,stamp,status,attempts,retry,reason,gid,digest,run_id,decoder,updated,source_stamp)
                  VALUES(?,?,'ok',0,0,NULL,?,?,?,?,?,?)""",
            (key, before, gid, digest, meta["id"], DECODER, now, source_stamp),
        )
        c.execute(
            "UPDATE imports SET activity_utc=?,algorithm=? WHERE path=?",
            (int(dt.datetime.fromisoformat(meta["utc"]).timestamp()), ALGORITHM, key),
        )
        _history(c, meta["id"], digest, gid, "indexed")
        set_value(c, "last_import", now)
        changed(c)
    return meta


def _signatures(c):
    """Only recheck loose FITs when a possible match changes, not on every queue write."""
    matches = {}
    for spec, digest, status in c.execute(
        "SELECT spec,digest,status FROM inventory WHERE status!='excluded' ORDER BY gid"
    ):
        when = int(dt.datetime.fromisoformat(json.loads(spec)["utc"]).timestamp())
        matches.setdefault(when, []).append((spec, digest, status))

    def for_start(start):
        if start is None:
            return ""
        rows = [row for t in range(start - 3, start + 4) for row in matches.get(t, ())]
        return hashlib.sha256(compact(rows).encode()).hexdigest() if rows else ""

    return for_start


def scan(c, root, *, importer=ingest, limit=40):
    """Reconcile only after a successful listing. No network dependency."""
    now = int(time.time())
    root = Path(root)
    entries = list(root.iterdir())
    _inventory(c, root)
    managed = {
        name: (json.loads(spec), digest)
        for name, spec, digest in c.execute(
            "SELECT filename,spec,digest FROM inventory WHERE status='ready' AND filename IS NOT NULL"
        )
    }
    match_stamp = (
        _signatures(c)
        if any(
            not path.name.startswith("garmin-") and path.suffix.lower() in (".fit", ".zip")
            for path in entries
        )
        else lambda _: ""
    )
    paths = {}
    for path in entries:
        if path.is_symlink() or path.suffix.lower() not in (".fit", ".zip") or not path.is_file():
            continue
        if path.name.startswith("garmin-") and path.name not in managed:
            continue
        paths[str(path.resolve())] = path
    prior = {
        r[0]: r[1:]
        for r in c.execute(
            "SELECT path,stamp,status,attempts,retry,decoder,source_stamp,gid,activity_utc,algorithm FROM imports"
        )
    }
    with c:
        for key, entry in prior.items():
            if (
                key not in paths
                and Path(key).parent == root.resolve()
                and entry[1] not in ("missing", "replaced")
            ):
                _unlink(c, key, "missing", "removed", now)
    processed = 0
    for key, path in sorted(paths.items(), key=lambda item: item[1].name, reverse=True):
        if processed >= limit:
            break
        try:
            marker = stamp(path)
        except OSError:
            continue
        old = prior.get(key)
        spec, digest = managed.get(path.name, (None, None))
        signature = compact(spec) if spec else match_stamp(old[7] if old else None)
        attempts = 0
        if old and old[0] == marker and old[4] == DECODER:
            if old[1] == "replaced":
                continue
            if old[5] == signature and old[1] != "missing" and (old[1] != "ok" or old[8] == ALGORITHM):
                if old[1] in ("ok", "excluded", "quarantine", "review") or old[3] > now:
                    continue
                attempts = old[2]
        processed += 1
        try:
            meta = importer(c, path, spec=spec, expected=digest)
            if not spec and meta:
                signature = match_stamp(int(dt.datetime.fromisoformat(meta["utc"]).timestamp()))
            with c:
                c.execute("UPDATE imports SET source_stamp=? WHERE path=?", (signature, key))
        except Exception as exc:
            attempts += 1
            retry = now + (0 if attempts == 1 else min(86400, 30 * 2 ** min(10, attempts)))
            status = "quarantine" if attempts >= MAX_RETRIES else "retry"
            reason = "invalid_file" if isinstance(exc, ValueError) else "read_or_database"
            if isinstance(exc, ExcludedSport):
                status, reason = "excluded", "non_running"
            elif isinstance(exc, NeedsReview):
                status, reason = "review", "ambiguous_or_changed"
            with c:
                _unlink(c, key, status, reason, now)
                c.execute(
                    """INSERT INTO imports(path,stamp,status,attempts,retry,reason,decoder,updated,source_stamp)
                          VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(path) DO UPDATE SET
                          stamp=excluded.stamp,status=excluded.status,attempts=excluded.attempts,
                          retry=excluded.retry,reason=excluded.reason,decoder=excluded.decoder,
                          updated=excluded.updated,source_stamp=excluded.source_stamp""",
                    (key, marker, status, attempts, retry, reason, DECODER, now, signature),
                )
                c.execute(
                    "UPDATE imports SET previous=?,candidate=? WHERE path=?",
                    (getattr(exc, "previous", None), getattr(exc, "candidate", None), key),
                )
    with c:
        set_value(c, "last_scan", now)
        set_value(c, "scan_backlog", int(processed >= limit))
    return processed


def utc(epoch):
    return dt.datetime.fromtimestamp(int(epoch), dt.timezone.utc).isoformat() if epoch else None


def coverage(c, first, last):
    begin, end = str(first), str(last)
    days = (dt.date.fromisoformat(end) - dt.date.fromisoformat(begin)).days + 1
    now = int(time.time())
    recent_day = str(dt.datetime.now(TZ).date() - dt.timedelta(days=6))
    checked, fresh = c.execute(
        """SELECT count(*),sum(checked>=? - CASE WHEN day>=? THEN 129600 ELSE 691200 END)
                                   FROM days WHERE day BETWEEN ? AND ?""",
        (now, recent_day, begin, end),
    ).fetchone()
    indexed = [
        json.loads(r[0])
        for r in c.execute(
            "SELECT meta FROM runs WHERE json_extract(meta,'$.date') BETWEEN ? AND ?", (begin, end)
        )
    ]
    sources = c.execute(
        """SELECT status,EXISTS(SELECT 1 FROM imports WHERE imports.gid=inventory.gid
                           AND imports.status='ok' AND (inventory.digest IS NULL OR imports.digest=inventory.digest))
                           FROM inventory WHERE day BETWEEN ? AND ?""",
        (begin, end),
    ).fetchall()
    missing = sum(not found and s not in ("excluded", "removed") for s, found in sources)
    removed = sum(s == "removed" for s, _ in sources)
    failures = c.execute(
        "SELECT count(*) FROM imports WHERE status IN ('retry','review','quarantine')"
    ).fetchone()[0]
    failed_downloads = sum(s == "quarantine" for s, _ in sources)
    unlinked = c.execute(
        """SELECT count(*) FROM runs WHERE json_extract(meta,'$.date') BETWEEN ? AND ?
                           AND NOT EXISTS(SELECT 1 FROM imports i JOIN inventory v ON i.gid=v.gid
                           WHERE i.status='ok' AND i.digest=runs.hash AND v.status='ready')""",
        (begin, end),
    ).fetchone()[0]
    incomplete = sum(
        bool(
            set(m.get("flags", []))
            & {
                "partial",
                "partial_source",
                "device_unverified",
                "distance_difference",
                "calibration_difference",
            }
        )
        for m in indexed
    )
    offline = setting(c, "source_offline") == "1"
    scan = int(setting(c, "last_scan", 0))
    stale = bool(checked and fresh != checked) or offline or bool(scan and now - scan > 900)
    most_recent_failure = int(setting(c, "inventory_error", 0))
    most_recent_success = int(setting(c, "inventory_success", 0))
    stale = stale or most_recent_failure > most_recent_success
    verified = fresh == days and not (
        missing
        or failures
        or failed_downloads
        or unlinked
        or incomplete
        or removed
        or stale
        or int(setting(c, "scan_backlog", 0))
    )
    status = "complete" if verified else "partial" if indexed or checked or sources else "unknown"
    return dict(
        coverage=status,
        range=[begin, end],
        scope="indexed running only",
        source_days=checked,
        expected_days=days,
        stale=stale,
        missing=missing if checked or sources else None,
        removed=removed,
        unverified=unlinked,
        partial=incomplete,
        failed_imports=failures,
        failed_downloads=failed_downloads,
        source_watermark=utc(most_recent_success),
        last_scan=utc(scan),
        inventory_failed=most_recent_failure > most_recent_success,
        last_import=utc(int(setting(c, "last_import", 0))),
    )


def load(c, run_id):
    row = c.execute("SELECT data FROM runs WHERE id=?", (run_id,)).fetchone()
    return json.loads(zlib.decompress(row[0]))
