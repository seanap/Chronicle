"""Back up cold state and switch volume generations with a durable recovery record."""

from __future__ import annotations

import datetime
import hashlib
import os
import secrets
import subprocess

from .base import Problem, atomic, need, output, read_file, validate
from .deployment import (
    local_image,
    private_run,
    resolve,
    save_config,
    stop,
    up,
    volume,
)

ARCHIVE = """import tarfile,sys,os
os.chdir("/app/state")
def safe(member):
    if not (member.isdir() or member.isfile()):
        raise ValueError("Non-regular state path")
    return member
with tarfile.open(mode="w|",fileobj=sys.stdout.buffer,dereference=False) as tar:
    tar.add(".",arcname="state",filter=safe)
"""

EXTRACT = """import tarfile,sys,os,pathlib,sqlite3
os.chdir("/app/state")
if os.listdir("."):
    raise ValueError("Nonempty destination")
with tarfile.open(mode="r|",fileobj=sys.stdin.buffer) as tar:
    root=False
    for f in tar:
        p=pathlib.PurePosixPath(f.name)
        if not p.parts or p.parts[0]!="state" or ".." in p.parts or not (f.isdir() or f.isfile()):
            raise ValueError("Unsafe archive entry")
        if len(p.parts)==1:
            if not f.isdir() or root:
                raise ValueError("Invalid root")
            root=True
            continue
        f.name=str(p.relative_to("state"))
        if os.path.exists(f.name):
            raise ValueError("Duplicate file")
        f.mode=0o700 if f.isdir() else 0o600
        tar.extract(f,filter="data")
    if not root: raise ValueError("Missing root")
for path in pathlib.Path(".").rglob("*"):
    if path.is_file() and path.suffix in (".db",".sqlite3",".sqlite"):
        with sqlite3.connect(str(path)) as db:
            if db.execute("PRAGMA quick_check").fetchone()!=("ok",): raise ValueError("Database check")
"""


def sha(stream):
    h = hashlib.sha256()
    for chunk in iter(lambda: stream.read(1048576), b""):
        h.update(chunk)
    stream.seek(0)
    return h.hexdigest()


def state_io(c, code, source=None, sink=None):
    name = volume(c, "state")
    need(
        not output("ps", "--filter", "volume=" + name, "--quiet"),
        "shared_state",
        "A running container is using this volume. Do not copy it live.",
    )
    mount = "type=volume,src=" + name + ",dst=/app/state" + (",readonly" if source is None else "")
    r = private_run(
        c["app"],
        "10002:10002",
        mount,
        "python",
        "-IB",
        "-c",
        code,
        stdout=sink if sink else subprocess.PIPE,
        input=source,
        timeout=1800,
        check=False,
    )
    need(r.returncode == 0, "archive_io", "Check available disk, archive integrity and state permissions.")


def snapshot(home, c):
    when = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    base = home / "backups"
    need(not base.is_symlink(), "backup_path", "Check the private backup directory.")
    dest = base / (when + "-" + secrets.token_hex(3))
    dest.mkdir(parents=True, mode=0o700)
    with (dest / "state.tar").open("x+b") as stream:
        state_io(c, ARCHIVE, sink=stream)
        stream.flush()
        os.fsync(stream.fileno())
        stream.seek(0)
        digest = sha(stream)
    atomic(dest / "backup.json", dict(config=c, sha256=digest))
    return dest.name


def recover_data(c, folder, local, arch):
    need(
        not folder.is_symlink() and not (folder / "state.tar").is_symlink(),
        "archive_path",
        "Check the backup directory and files.",
    )
    b = read_file(folder / "backup.json")
    saved = validate(b["config"], local)
    app = saved["app"]
    if not output("image", "inspect", "--format", "{{.Id}}", app, check=False):
        app = resolve(app, arch, local=local)
    local_image(app, arch, "install")
    # Restore into a fresh private volume. Never extract a tar onto the host.
    target = dict(
        c,
        volume=secrets.token_hex(6),
        app=app,
        tz=saved["tz"],
        sources=saved["sources"],
        access="read",
        descriptions=False,
        remote=False,
        active=True,
    )
    with (folder / "state.tar").open("rb") as stream:
        need(sha(stream) == b["sha256"], "checksum", "Use a trusted backup with its matching manifest.")
        volume(target, "state", True)
        state_io(target, EXTRACT, source=stream)
    return target


def rollback_changes(home, before, attempt):
    stop(home, attempt, remove=True)
    save_config(home, before)
    if before["active"]:
        up(home, before)
    (home / "pending.json").unlink(missing_ok=True)


def swap(home, c, target, *, restore=None, local=False, arch=None, backup=True, copy=False):
    """Keep the old volumes until the replacement is healthy. Journal first."""
    journal = home / "pending.json"
    atomic(journal, dict(previous=c, attempt=target))
    saved = None
    try:
        stop(home, c, remove=(c["remote"] != target["remote"] or not target["active"] or bool(restore)))
        if backup:
            saved = snapshot(home, c)
        if restore:
            target = recover_data(c, restore, local, arch)
        if copy:
            # Start an update on a cold copy. A failed migration cannot contaminate
            # the previous image's data or result in mixed worker/API versions.
            restored = recover_data(c, home / "backups" / saved, local, arch)
            target = dict(target, volume=restored["volume"])
        atomic(journal, dict(previous=c, attempt=target))
        if target["active"]:
            up(home, target)
        if copy or restore:
            atomic(home / "rollback.json", c)
        save_config(home, target)
        journal.unlink()
        return target, saved
    except (Exception, KeyboardInterrupt):
        try:
            rollback_changes(home, c, target)
        except (Exception, KeyboardInterrupt):
            raise Problem("recovery_pending", "Previous state retained. Check the engine and run resume.")
        raise Problem(
            "rolled_back",
            "The change failed. The previous configuration was restored. Check status.",
            backup=saved,
        )
