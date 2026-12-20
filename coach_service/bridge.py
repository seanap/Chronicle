"""Optional outbound Drive transport. Uses an existing read-only Chronicle index."""

import datetime as dt
import hashlib
import json
import os
import re
import sqlite3
import sys
import tempfile
import time
from contextlib import closing, contextmanager
from pathlib import Path

from .engine import MAX_REQUEST, answer, strict_json
from .fit import TZ
from .store import VERSION, compact, db, setting, utc

STATE = Path(os.getenv("COACH_DRIVE_STATE", "coach-drive"))
INDEX = Path(os.getenv("COACH_INDEX") or Path(os.getenv("STATE_DIR", "state")) / "coach" / "coach.db")
SCOPE = ["https://www.googleapis.com/auth/drive.file"]
BASE = "https://www.googleapis.com/drive/v3/files"
UPLOAD = "https://www.googleapis.com/upload/drive/v3/files"
SLOTS = ("Ask", "Answer", "Pip Ask", "Pip Answer", "Now")
FOLDER = "application/vnd.google-apps.folder"
LIFETIME = 7 * 86400


def save(path, raw):
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf8", delete=False) as fp:
        tmp = Path(fp.name)
        fp.write(raw)
    try:
        tmp.chmod(0o600)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def connect(init=False):
    from google.auth.transport.requests import AuthorizedSession
    from google.oauth2.credentials import Credentials

    token = STATE / "token.json"
    if init:
        from google_auth_oauthlib.flow import InstalledAppFlow

        auth = InstalledAppFlow.from_client_secrets_file(
            str(STATE / "client.json"), SCOPE
        ).run_local_server(host="127.0.0.1", port=0, prompt="consent")
        if not auth.refresh_token:
            raise RuntimeError("missing refresh token")
    else:
        auth = Credentials.from_authorized_user_file(str(token), SCOPE)
    return AuthorizedSession(auth)


def setup():
    path = STATE / "ids.json"
    token = STATE / "token.json"
    ids = json.loads(path.read_text(encoding="utf8")) if path.exists() else {}
    if set(ids) == set(SLOTS) | {"folder"}:
        raise SystemExit("Already initialized. Use reauthorize to preserve IDs.")
    if ids and not token.exists():
        raise SystemExit("Partial mailbox. Restore its original token before resuming setup.")
    initialize = not token.exists()
    with connect(initialize) as session:
        if initialize:
            save(token, session.credentials.to_json())
        if ids:
            private(session, ids, partial=True)
        for name in ("folder",) + SLOTS:
            if name in ids:
                continue
            folder = name == "folder"
            payload = {
                "name": "Chronicle Coach" if folder else f"Chronicle {name}.txt",
                "mimeType": FOLDER if folder else "text/plain",
            }
            if not folder:
                payload["parents"] = [ids["folder"]]
            response = session.post(BASE, json=payload, timeout=15)
            response.raise_for_status()
            ids[name] = response.json()["id"]
            save(path, compact(ids))
        private(session, ids)
    print("Created private mailbox. Keep the same ids.json with token.json.")


def _ids(ids, partial=False):
    if (
        not isinstance(ids, dict)
        or "folder" not in ids
        or set(ids) - set(SLOTS) - {"folder"}
        or (not partial and set(ids) != set(SLOTS) | {"folder"})
        or not all(isinstance(i, str) and re.fullmatch(r"[A-Za-z0-9_-]{3,200}", i) for i in ids.values())
        or len(set(ids.values())) != len(ids)
    ):
        raise ValueError("invalid mailbox configuration")


def private(session, ids, *, partial=False):
    _ids(ids, partial)
    modified = {}
    for name, file_id in ids.items():
        response = session.get(
            BASE + "/" + file_id,
            params={
                "fields": "id,mimeType,shared,ownedByMe,trashed,parents,modifiedTime,capabilities(canEdit)"
            },
            timeout=10,
        )
        response.raise_for_status()
        meta = response.json()
        if (
            meta.get("id") != file_id
            or meta.get("shared") is not False
            or meta.get("ownedByMe") is not True
            or meta.get("trashed") is not False
            or not meta.get("capabilities", {}).get("canEdit")
            or meta.get("mimeType") != (FOLDER if name == "folder" else "text/plain")
            or (name != "folder" and meta.get("parents") != [ids["folder"]])
            or (name.endswith("Ask") and not meta.get("modifiedTime"))
        ):
            raise RuntimeError("mailbox must be private and editable")
        modified[name] = meta.get("modifiedTime")
    return modified


def read(session, file_id):
    with session.get(BASE + "/" + file_id, params={"alt": "media"}, timeout=10, stream=True) as response:
        response.raise_for_status()
        body = bytearray()
        for chunk in response.iter_content(MAX_REQUEST + 1):
            body.extend(chunk)
            if len(body) > MAX_REQUEST:
                raise ValueError("oversize")
        return body.decode("utf8").strip()


def write(session, file_id, obj):
    body = compact(obj).encode()
    if len(body) > 8192:
        raise ValueError("reply too large")
    response = session.patch(
        UPLOAD + "/" + file_id,
        params={"uploadType": "media"},
        headers={"Content-Type": "text/plain; charset=UTF-8"},
        data=body,
        timeout=10,
    )
    response.raise_for_status()


def handle(c, raw, *, index=None, modified=None):
    q = strict_json(raw)
    rid = q.pop("rid", None)
    if not isinstance(rid, str) or not re.fullmatch(r"[A-Za-z0-9_-]{6,48}", rid):
        raise ValueError("invalid rid")
    now = int(time.time())
    digest = hashlib.sha256(json.dumps({**q, "rid": rid}, sort_keys=True).encode()).hexdigest()
    with c:
        c.execute(
            "INSERT OR IGNORE INTO expired SELECT rid,digest,expires FROM replies WHERE expires<=?",
            (now,),
        )
        c.execute("DELETE FROM replies WHERE expires<=?", (now,))
        c.execute("DELETE FROM expired WHERE expired<?", (now - 30 * 86400,))
    previous = c.execute("SELECT digest,result FROM replies WHERE rid=?", (rid,)).fetchone()
    if previous:
        if previous[0] != digest:
            return {"rid": rid, "error": "ID already used"}
        return json.loads(previous[1])
    if c.execute("SELECT 1 FROM expired WHERE rid=?", (rid,)).fetchone():
        return {"rid": rid, "error": "expired, use a new ID"}
    if modified:
        sent = dt.datetime.fromisoformat(modified.replace("Z", "+00:00"))
        if sent.tzinfo is None or not -60 <= now - sent.timestamp() <= 300:
            return {"rid": rid, "error": "stale request, use a new ID"}
    source = index if index is not None else c
    revision = setting(source, "revision", "0")
    data = answer(source, q)
    result = dict(rid=rid, utc=utc(now), expires=utc(now + LIFETIME), revision=revision, data=data)
    status = "error" if isinstance(data, dict) and "error" in data else "ok"
    with c:
        c.execute(
            "INSERT INTO replies(rid,digest,result,created,expires,status,snapshot) VALUES(?,?,?,?,?,?,?)",
            (rid, digest, compact(result), now, now + LIFETIME, status, revision),
        )
    return result


def snapshot(c):
    today = dt.datetime.now(TZ).date().isoformat()
    week = answer(c, {"op": "week", "date": today})
    return dict(
        version=VERSION,
        today=today,
        failed_imports=week["failed_imports"],
        coverage=week["coverage"],
        source_watermark=week["source_watermark"],
        runs=answer(c, {"op": "recent", "limit": 3, "date": today}),
        week_through_today=week,
    )


def exchange(c, session, ids, prefix, last, *, index=None):
    ask = prefix + "Ask"
    try:
        raw = read(session, ids[ask])
    except (ValueError, UnicodeError):
        raw = "!invalid"
    if not raw:
        last.pop(ask, None)
        return False
    if raw == last.get(ask):
        return False
    modified = private(session, ids)
    try:
        if index is None:
            with reading() as source:
                result = handle(c, raw, index=source, modified=modified.get(ask))
        else:
            result = handle(c, raw, index=index, modified=modified.get(ask))
    except (ValueError, TypeError, KeyError, RecursionError):
        result = {"error": "invalid JSON request, size or rid"}
    write(session, ids[prefix + "Answer"], result)
    last[ask] = raw
    return True


@contextmanager
def single_worker():
    # The OS releases the lock on restart. Both processes must share this state directory.
    with (STATE / "worker.lock").open("a+b") as fp:
        if os.name == "nt":
            import msvcrt

            fp.seek(0)
            msvcrt.locking(fp.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fp, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


@contextmanager
def reading():
    with closing(sqlite3.connect(INDEX.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)) as index:
        index.execute("PRAGMA query_only=ON")
        index.execute("BEGIN")
        yield index


def poll(mailbox, session, ids, last, sent):
    # Never hold an index transaction during network transfers.
    with reading() as index:
        today = dt.datetime.now(TZ).date()
        stale = time.time() - int(setting(index, "last_scan", 0)) > 900
        watermark = int(setting(index, "inventory_success", 0))
        marker = (
            today,
            setting(index, "revision", "0"),
            setting(index, "source_offline"),
            stale,
            time.time() - watermark > 129600,
        )
        brief = snapshot(index) if marker != sent else None
    if brief:
        private(session, ids)
        write(session, ids["Now"], brief)
    active = failed = False
    for prefix in ("", "Pip "):
        try:
            active = exchange(mailbox, session, ids, prefix, last) or active
        except Exception as exc:
            print("Drive slot unavailable", type(exc).__name__, flush=True)
            failed = True
    if failed:
        raise RuntimeError("slot unavailable")
    return marker, active


def loop():
    with single_worker(), closing(db(STATE / "mailbox.db")) as mailbox:
        session = None
        last = {}
        sent = None
        delay = 5
        while True:
            try:
                if session is None:
                    ids = json.loads((STATE / "ids.json").read_text(encoding="utf8"))
                    session = connect()
                    private(session, ids)
                    last.clear()
                sent, active = poll(mailbox, session, ids, last, sent)
                save(STATE / "heartbeat", str(int(time.time())))
                delay = 4 if active else min(15, delay + 3)
            except Exception as exc:
                print("Drive sync deferred", type(exc).__name__, flush=True)
                if session is not None:
                    session.close()
                session = None
                delay = min(300, 2 * delay)
            time.sleep(delay)


def main():
    STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    if sys.argv[1:] == ["setup"]:
        setup()
    elif sys.argv[1:] == ["reauthorize"]:
        ids = json.loads((STATE / "ids.json").read_text(encoding="utf8"))
        with connect(True) as session:
            private(session, ids)
            save(STATE / "token.json", session.credentials.to_json())
    elif sys.argv[1:] == ["run"]:
        loop()
    elif sys.argv[1:] == ["health"]:
        stamp = STATE / "heartbeat"
        raise SystemExit(0 if stamp.is_file() and 0 <= time.time() - stamp.stat().st_mtime < 180 else 1)
    else:
        raise SystemExit("python -m coach_service.bridge setup | reauthorize | run | health")


if __name__ == "__main__":
    main()
