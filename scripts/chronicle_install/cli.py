"""Install and manage Chronicle using an existing local Linux container engine."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import platform
import re
import secrets
import time
import webbrowser
from pathlib import Path

from .base import (
    ACTIONS,
    AGENT,
    REPO,
    SCHEMA,
    SOURCES,
    Problem,
    atomic,
    containers,
    default_home,
    docker,
    engine,
    exclusive,
    host_info,
    install_home,
    need,
    port_free,
    read_file,
    validate,
)
from .deployment import (
    local_image,
    owned,
    paired_agent,
    probe,
    read_status,
    resolve,
    save_config,
    stop,
    up,
    validate_timezone,
    volume,
)
from .enrollment import connect
from .recovery import rollback_changes, snapshot, swap


def select_port(value):
    if value:
        need(
            1024 <= value <= 65535 and port_free(value),
            "port_conflict",
            "Choose another local port. No existing application will be stopped.",
        )
        return value
    for n in range(1609, 1650):
        if port_free(n):
            return n
    raise Problem("port_conflict", "Choose a free port with --port.")


def sources_url(c):
    names = ",".join(c["sources"])
    return f"http://localhost:{c['port']}/setup?sources=" + names


def source_wait(c, seconds):
    end = time.monotonic() + seconds
    while True:
        status = read_status(c)
        if (
            not status.get("pending")
            or time.monotonic() >= end
            or any(
                value in {"reauthorize", "unavailable", "rate_limited"}
                for value in status.get("sources", {}).values()
            )
        ):
            return status
        time.sleep(3)


def choose_source(s):
    parts = list(dict.fromkeys(s.split(","))) if s else []
    need(set(parts) <= set(SOURCES), "source", "Choose only supported Sources.")
    return parts


def install(home, args, arch, local):
    app = resolve(args.image or REPO + ":latest", arch, local=local)
    project = "chronicle-" + secrets.token_hex(6)
    c = validate(
        dict(
            schema=SCHEMA,
            project=project,
            app=app,
            agent=None,
            volume=secrets.token_hex(6),
            identity=secrets.token_hex(6),
            port=select_port(args.port),
            sources=choose_source(args.sources),
            remote=False,
            access="read",
            descriptions=False,
            tz=args.timezone,
            active=True,
        ),
        local,
    )
    validate_timezone(app, c["tz"])
    need(not owned(c), "collision", "Check conflicting project ownership.")
    atomic(home / "initializing.json", c)
    volume(c, "state", True)
    save_config(home, c)
    (home / "initializing.json").unlink()
    up(home, c)
    return c


def confirm(args):
    need(
        args.yes,
        "approval",
        "Explain the effect and obtain authorization before passing --yes.",
        operation=args.action,
    )


def plan_info(host, eng):
    notes = []
    if host["free_gib"] < 5:
        notes.append("low_host_space")
    if eng["memory_mib"] < 2048:
        notes.append("low_engine_memory")
    if host["arch"] != eng["arch"]:
        notes.append("host_engine_mismatch")
    if host["os"] in {"Windows", "Darwin"} or host.get("wsl2"):
        notes.append("requires_awake_engine")
    if not host["port_available"]:
        notes.append("port_in_use")
    return notes


def mutate(home, args, c, arch, local):
    action = args.action
    saved = None
    journal = home / "pending.json"
    if journal.exists():
        need(action == "resume", "interrupted", "Run resume to recover the last known configuration.")
        data = read_file(journal)
        previous = validate(data["previous"], local)
        failed = validate(data["attempt"], local)
        need(
            previous["project"] == failed["project"] == c["project"],
            "journal",
            "Inspect the private recovery record.",
        )
        rollback_changes(home, previous, failed)
        return previous, None
    if action == "uninstall":
        if c["active"]:
            return swap(home, c, dict(c, active=False, remote=False, access="read", descriptions=False))
        return c, None
    if action == "install" and not c["active"]:
        action = "resume"
    if action != "resume":
        need(c["active"], "inactive", "Run resume to start the retained installation.")
    if action in {"install", "resume", "repair"}:
        target = dict(c, active=True)
        if args.sources is not None:
            target["sources"] = choose_source(args.sources)
        if action == "repair" and args.port and args.port != c["port"]:
            target["port"] = select_port(args.port)
            return swap(home, c, target)
        health = read_status(target)
        if health.get("restart_required"):
            need(
                not any(s in {"checking", "mfa"} for s in health["sources"].values()),
                "challenge_pending",
                "Complete Garmin sign-in in Sources first.",
            )
        if not health["ready"] or health["restart_required"] or action == "repair":
            up(home, target, recreate=action == "repair" or health.get("restart_required", False))
        save_config(home, target)
        return target, None
    if action == "connect":
        return connect(home, c, args, arch, local)
    if action == "disconnect":
        if not c["remote"]:
            return c, None
        return swap(home, c, dict(c, remote=False, access="read"))
    if action == "access":
        need(
            args.access is not None or args.descriptions is not None,
            "access",
            "Choose --access read|plan|deliver or --descriptions on|off.",
        )
        target = c.copy()
        if args.access:
            need(c["remote"] or args.access == "read", "remote_off", "Connect SentinelX first.")
            if args.access == "deliver":
                need(
                    read_status(c).get("sources", {}).get("garmin") == "verified",
                    "garmin_pending",
                    "Check Garmin in Sources before enabling delivery.",
                )
            target["access"] = args.access
        if args.descriptions is not None:
            target["descriptions"] = args.descriptions == "on"
        if target == c:
            return c, None
        return swap(home, c, target)
    if action == "backup":
        atomic(journal, dict(previous=c, attempt=c))
        try:
            stop(home, c)
            saved = snapshot(home, c)
        finally:
            up(home, c)
            journal.unlink()
        return c, saved
    if action == "restore":
        need(args.backup, "backup", "Choose an intact backup directory with --backup.")
        folder = Path(args.backup)
        if not folder.is_absolute():
            need(
                re.fullmatch(r"[0-9]{8}T[0-9]{6}Z-[a-f0-9]{6}", args.backup),
                "backup",
                "Choose a backup ID or an absolute private directory.",
            )
            folder = home / "backups" / folder
        need(folder.is_dir(), "backup", "Check backup location.")
        return swap(home, c, c, restore=folder, local=local, arch=arch)
    if action == "rollback":
        path = home / "rollback.json"
        need(path.exists(), "no_rollback", "Restore a verified backup instead.")
        previous = validate(read_file(path), local)
        need(
            previous["project"] == c["project"] and previous["volume"] != c["volume"],
            "rollback",
            "Verify prior generation.",
        )
        volume(previous, "state")
        local_image(previous["app"], arch, "install")
        target = dict(
            previous, active=True, remote=False, access="read", descriptions=False, identity=c["identity"]
        )
        target, saved = swap(home, c, target)
        path.unlink()
        return target, saved
    if action == "update":
        ref = resolve(args.image or REPO + ":latest", arch, local=local)
        target = dict(c, app=ref)
        if c["remote"]:
            target["agent"] = paired_agent(ref, args.agent_image, arch, local)
        if target == c:
            return c, None
        return swap(home, c, target, local=local, arch=arch, copy=True)
    raise Problem("unsupported", "Check --help.")


def diagnostic(c, eng, status):
    # An allowlist, not a redaction regex. Never include selected providers, URLs,
    # user paths, raw logs, account names, activity totals, or free-form messages.
    return dict(
        schema=SCHEMA,
        system=platform.system(),
        engine_arch=eng["arch"],
        docker=re.match(r"\d+\.\d+", eng["engine"])[0],
        compose=eng["compose"].split("-")[0],
        services=status["services"],
        ready=status["ready"],
        coach=status.get("coach", "unknown"),
        release=c["app"].split("@")[-1] if "@" in c["app"] else "candidate",
    )


def perform(args):
    home = install_home(Path(args.home) if args.home else default_home())
    action = args.action
    local = args.candidate
    need(
        not local or (args.home and home != default_home().resolve()),
        "test_home",
        "Use an isolated temporary --home for candidate images.",
    )
    host = host_info(home, args.port or 1609) if action in {"doctor", "install"} else None
    try:
        eng = engine()
    except Problem as exc:
        if host:
            exc.details["host"] = host
        raise
    arch = eng["arch"]
    record = home / "install.json"
    start = home / "initializing.json"
    exists = record.exists()
    rows = containers()
    c = validate(read_file(record), local) if exists else None
    others = [r for r in rows if not c or r["owner"] != c["project"]]
    if action == "doctor":
        result = dict(
            host=host,
            docker=eng,
            warnings=plan_info(host, eng),
            installation="managed"
            if c
            else "interrupted"
            if start.exists()
            else "external"
            if others
            else "new",
            other_roles=len(others),
            recovery_pending=(home / "pending.json").exists(),
        )
        if c:
            result["ready"] = read_status(c)["ready"]
        return result
    if others and not c:
        if action in {"status", "verify", "diagnostics"}:
            return dict(
                installation="external",
                roles=len(others),
                running=sum(r["state"] == "running" for r in others),
                next="Use the existing project's runbook. No managed takeover.",
            )
        raise Problem(
            "existing_project", "Reuse the existing Docker or Dockge installation. See docs/INSTALL.md."
        )
    if action == "uninstall" and not c and not start.exists():
        return dict(installation="absent", changed=False)
    mutating = action not in {"status", "verify", "diagnostics", "sources"}
    if mutating:
        confirm(args)
        install_home(home, create=True)
    if not c:
        need(
            action == "install" or (action == "resume" and start.exists()),
            "absent",
            "Run doctor and install first.",
        )
        need(
            not any(p.name not in {".lock", "initializing.json", "compose.yaml"} for p in home.iterdir()),
            "home_not_empty",
            "Choose a new private home or resume the existing installation.",
        )
        if host:
            need(
                host["home_writable"] and host["free_gib"] >= 1,
                "space",
                "Check host disk space and write access.",
            )
            need(
                host["arch"] == arch or host["arch"] == "unknown",
                "architecture",
                "Select a Docker engine matching the host CPU.",
            )
        need(
            int(eng["engine"].split(".")[0]) >= 28,
            "docker_version",
            "Use Docker Engine 28 or later for private loopback publishing.",
        )
    saved = None
    with exclusive(home) if mutating else contextlib.nullcontext():
        if mutating:
            need(
                (not record.exists() and c is None) or (record.exists() and read_file(record) == c),
                "changed",
                "The installation changed. Check status and retry.",
            )
        if c is None:
            if start.exists():
                c = validate(read_file(start), local)
                volume(c, "state", True)
                save_config(home, c)
                start.unlink()
                up(home, c)
            else:
                c = install(home, args, arch, local)
        elif mutating:
            c, saved = mutate(home, args, c, arch, local)
        if action == "sources":
            if args.open:
                need(read_status(c)["ready"], "not_ready", "Run resume, then open Sources.")
                webbrowser.open(sources_url(c))
            status = source_wait(c, args.wait)
        else:
            status = read_status(c)
        if action == "diagnostics":
            return diagnostic(c, eng, status)
        if action == "verify":
            need(status["ready"], "not_ready", "Check doctor and run repair if necessary.", health=status)
            need(
                not status.get("restart_required"),
                "restart",
                "Run resume to apply saved settings.",
                health=status,
            )
            if c["remote"]:
                need(probe(c), "agent_probe", "Check the restricted policy, peer UID and socket volume.")
                agent = owned(c)[AGENT]
                hub = docker(
                    "exec",
                    agent["cid"],
                    "python",
                    "-IB",
                    "/opt/chronicle/agent.py",
                    "verify",
                    check=False,
                    timeout=45,
                )
                need(
                    hub.returncode == 0,
                    "hub_check",
                    "Check networking and the SentinelX account before reauthorizing.",
                )
                status["sentinel"] = "agent_and_hub_verified"
            if status.get("coach") in {"stale", "review", "deferred", "unavailable", "off", "unknown"}:
                status["next"] = "Review Coach import health privately. Do not infer complete history."
        if saved:
            status["backup"] = saved
        if status.get("pending"):
            status["sources_url"] = sources_url(c)
            status.setdefault(
                "next", "Finish or verify selected integrations in Sources. Leave unused sources off."
            )
        if action == "sources":
            status["sources_url"] = sources_url(c)
        if (home / "pending.json").exists():
            status["next"] = "Run resume to finish recovery."
        if action == "disconnect":
            status["next"] = (
                "Remote service stopped. Revoke the host in SentinelX to invalidate its credential."
            )
        if action == "uninstall":
            status["next"] = (
                "Stopped. Data and private credentials retained. Revoke remote access separately."
            )
        if action in {"restore", "rollback"}:
            status["next"] = (
                "Reconcile provider changes. Reconnect SentinelX and reauthorize writes separately."
            )
        if status.get("restart_required"):
            status["next"] = "Complete any sign-in and run resume to apply settings."
        status["stage"] = (
            "stopped"
            if not c["active"]
            else "repair"
            if not status["ready"]
            else "pending_sources"
            if status.get("pending")
            else "resume"
            if status.get("restart_required")
            else "running"
        )
        status.update(
            installation="managed",
            port=c["port"],
            descriptions=c["descriptions"],
            release=c["app"],
            schema=SCHEMA,
        )
        return status


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=ACTIONS)
    parser.add_argument("--home", help="Private installation directory outside source control")
    parser.add_argument("--yes", action="store_true", help="Apply the authorized change")
    parser.add_argument("--sources", help="Comma-separated sources for install or resume")
    parser.add_argument("--port", type=int, help="Local port for install or repair")
    parser.add_argument("--timezone", default="UTC", help="IANA timezone for new installs")
    parser.add_argument("--open", action="store_true", help="Open Sources in the local browser")
    parser.add_argument("--wait", type=int, default=0, help="Wait up to 600 seconds for source checks")
    parser.add_argument(
        "--headless", action="store_true", help="Report loopback enrollment port for SSH forwarding"
    )
    parser.add_argument("--renew", action="store_true", help="Explicitly replace a revoked enrollment")
    parser.add_argument("--access", choices=["read", "plan", "deliver"])
    parser.add_argument(
        "--descriptions", choices=["on", "off"], help="Allow or disable Strava activity edits"
    )
    parser.add_argument("--backup", help="Backup id or absolute path for restore")
    parser.add_argument("--image", help="Exact Chronicle registry digest")
    parser.add_argument("--agent-image", help="Exact SentinelX adapter registry digest")
    parser.add_argument("--candidate", action="store_true", help="Contributor-only isolated local image mode")
    args = parser.parse_args(argv)
    if os.name != "nt":
        os.umask(0o077)
    try:
        need(0 <= args.wait <= 600, "wait", "Choose a wait of 0 to 600 seconds.")
        result = perform(args)
        print(json.dumps(dict(ok=True, **result), separators=(",", ":")))
        return 0
    except Problem as e:
        error = e.details
    except KeyboardInterrupt:
        error = dict(code="interrupted", next="Run status and resume.")
    except Exception as e:
        error = dict(
            code="local_error",
            kind=type(e).__name__,
            next="Inspect doctor, metadata integrity and private storage. Retry resume.",
        )
    print(json.dumps(dict(ok=False, **error), separators=(",", ":")))
    return 2
