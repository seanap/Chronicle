"""Render the private Compose project, select published images and verify role health."""

from __future__ import annotations

import json
import re
import socket
import time

from .base import (
    AGENT,
    API,
    CANDIDATE,
    IMAGE,
    LABEL,
    REPO,
    ROLES,
    SOURCES,
    WORKER,
    Problem,
    atomic,
    containers,
    docker,
    need,
    output,
)


def volumes(c):
    p = c["project"]
    return {
        "state": p + "-data-" + c["volume"],
        "identity": p + "-identity-" + c["identity"],
        "socket": p + "-socket",
    }


def true(value):
    return "true" if value else "false"


def compose_config(c):
    """Use one Linux engine for all roles, including the optional Unix socket."""
    env = dict(
        CHRONICLE_MANAGED="true",
        STATE_DIR="/app/state",
        TIMEZONE=c["tz"],
        ENABLE_COACH="true",
        ENABLE_AGENT_CONTROL_API="false",
        ENABLE_EDITOR_AI="false",
        ENABLE_QUIET_HOURS="false",
        ENABLE_GARMIN="false",
        ENABLE_INTERVALS="false",
        ENABLE_CRONO_API="false",
        ENABLE_WEATHER="false",
        ENABLE_SMASHRUN="false",
        CHRONICLE_STRAVA_WRITES=true(c["descriptions"]),
    )

    def service(role, image, user):
        return dict(
            image=image,
            user=user,
            cap_drop=["ALL"],
            security_opt=["no-new-privileges:true"],
            read_only=True,
            tmpfs=["/tmp:rw,noexec,nosuid,size=32m,mode=1777"],
            restart="unless-stopped",
            labels={LABEL: c["project"]},
            volumes=[],
            networks=[role],
            # Vendor errors can include URLs, identities and provider data. Managed
            # deployments use the allowlisted status endpoint for durable diagnostics.
            logging={"driver": "none"},
        )

    app = service(API, c["app"], "10002:10002")
    app.update(
        command=[
            "gunicorn",
            "--bind",
            "0.0.0.0:1609",
            "--workers",
            "1",
            "--threads",
            "6",
            "--timeout",
            "120",
            "chronicle.api_server:app",
        ],
        environment=env.copy(),
        ports=[f"127.0.0.1:{c['port']}:1609"],
        volumes=["state:/app/state"],
    )
    worker = service(WORKER, c["app"], "10002:10002")
    worker.update(
        command=["python", "-m", "chronicle.worker"], environment=env.copy(), volumes=["state:/app/state"]
    )

    def health(*command):
        return dict(test=["CMD", *command], interval="30s", timeout="12s", retries=3, start_period="30s")

    app["healthcheck"] = health(
        "python",
        "-c",
        "import urllib.request; urllib.request.urlopen('http://127.0.0.1:1609/ready',timeout=6)",
    )
    worker["healthcheck"] = health(
        "python",
        "-c",
        "from chronicle.config import Settings; from chronicle.storage import is_worker_healthy; import sys; s=Settings.from_env(); sys.exit(not is_worker_healthy(s.processed_log_file, s.worker_health_max_age_seconds))",
    )
    services = {WORKER: worker, API: app}
    vol = volumes(c)
    if c["remote"]:
        worker["volumes"].append("socket:/run/chronicle-coach")
        worker["environment"].update(
            COACH_SENTINEL_UID="10001",
            COACH_SENTINEL_WRITES=true(c["access"] != "read"),
            ENABLE_COACH_GARMIN_SYNC=true(c["access"] == "deliver"),
        )
        agent = service(AGENT, c["agent"], "10001:10001")
        agent.update(
            environment={"CHRONICLE_SENTINEL_PROFILE": c["access"]},
            volumes=["identity:/var/lib/sentinelx", "socket:/var/lib/chronicle-coach:ro"],
            depends_on=[WORKER],
            mem_limit="192m",
            pids_limit=32,
            healthcheck=health("python", "-IB", "/opt/chronicle/agent.py", "probe"),
        )
        services[AGENT] = agent
    else:
        vol = {"state": vol["state"]}
    return dict(
        name=c["project"],
        services=services,
        networks={role: {} for role in services},
        volumes={key: dict(external=True, name=name) for key, name in vol.items()},
    )


def compose(home, c, *args, **options):
    # Ignore arbitrary overrides and do not source the calling project's .env.
    canonical = compose_config(c)
    path = home / "compose.yaml"
    if path.exists():
        need(not path.is_symlink(), "redirected_compose", "Check the managed directory.")
    # Render from the validated model every time. Do not execute or interpolate edited YAML.
    return docker(
        "compose",
        "--project-directory",
        str(home),
        "-p",
        c["project"],
        "-f",
        "-",
        *args,
        cwd=home,
        input=json.dumps(canonical).encode(),
        **options,
    )


def local_image(ref, platform_name, role):
    fmt = (
        '{{.Id}}|{{.Os}}|{{.Architecture}}|{{index .Config.Labels "org.chronicle.'
        + role
        + '"}}|{{index .Config.Labels "org.opencontainers.image.revision"}}|{{join .RepoDigests ","}}'
    )
    row = output("image", "inspect", "--format", fmt, ref, check=False).split("|")
    need(len(row) == 6, "image_missing", "Pull the recorded release digest on this engine.")
    need(
        row[1:4] == ["linux", platform_name, "1"],
        "incompatible_image",
        "Use a published Chronicle installer release matching the Docker CPU.",
    )
    return row[0], row[4], row[5].split(",")


def resolve(ref, arch, role="install", local=False):
    if local:
        kind = "candidate" if role == "install" else "sentinel"
        need(
            re.fullmatch(CANDIDATE, ref) and ref.startswith("chronicle-" + kind + ":"),
            "candidate",
            "Use an isolated local tag for the requested role.",
        )
        local_image(ref, arch, role)
        return ref
    tag_ok = (
        ref == REPO + ":latest" if role == "install" else re.fullmatch(REPO + r":sentinel-[a-f0-9]{40}", ref)
    )
    need(tag_ok or re.fullmatch(IMAGE, ref), "image", "Choose the published registry tag or exact digest.")
    result = docker("pull", "--quiet", "--platform", "linux/" + arch, ref, check=False, timeout=600)
    need(
        result.returncode == 0,
        "pull_failed",
        "Check registry access, storage, rate limits and Linux architecture. Retry without changing the current stack.",
    )
    _, revision, digests = local_image(ref, arch, role)
    matches = [d for d in digests if re.fullmatch(IMAGE, d)]
    need(
        re.fullmatch(r"[0-9a-f]{40}", revision) and len(matches) == 1,
        "release",
        "Cannot verify the release revision and Docker Hub digest.",
    )
    return matches[0]


def paired_agent(app, requested, arch, local):
    if local:
        return resolve(requested or "", arch, "sentinel", True)
    revision = local_image(app, arch, "install")[1]
    need(re.fullmatch("[0-9a-f]{40}", revision), "release", "Check the installed revision before connecting.")
    agent = resolve(requested or REPO + ":sentinel-" + revision, arch, "sentinel")
    need(
        local_image(agent, arch, "sentinel")[1] == revision,
        "agent_revision",
        "Use the adapter for this exact application revision.",
    )
    return agent


def owned(c):
    ours = []
    for row in containers():
        if row["project"] == c["project"] or row["owner"] == c["project"]:
            need(
                row["owner"] == row["project"] == c["project"] and row["role"] in ROLES + (AGENT,),
                "collision",
                "Inspect the existing project. Its owner or service labels do not match.",
            )
            ours.append(row)
    need(
        len(set(r["role"] for r in ours)) == len(ours),
        "duplicates",
        "Resolve duplicate service containers before continuing.",
    )
    return {r["role"]: r for r in ours}


def volume(c, key, create=False):
    name = volumes(c)[key]
    fmt = '{{index .Labels "' + LABEL + '"}}|{{.Driver}}|{{len .Options}}'
    marker = output("volume", "inspect", "--format", fmt, name, check=False)
    if not marker and create:
        docker("volume", "create", "--label", LABEL + "=" + c["project"], name)
        marker = output("volume", "inspect", "--format", fmt, name)
    need(
        marker == c["project"] + "|local|0",
        "volume",
        "Check this engine, volume ownership and backup. Never initialize over lost state.",
    )
    return name


def private_run(image, user, mount, *args, network=False, **kwargs):
    return docker(
        "run",
        "--rm",
        "--pull",
        "never",
        "-i",
        "--read-only",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--tmpfs",
        "/tmp:rw,noexec,nosuid,size=32m,mode=1777",
        "--user",
        user,
        "--mount",
        mount,
        *(["--network", "none"] if not network else []),
        image,
        *args,
        **kwargs,
    )


def validate_timezone(app, timezone):
    # Windows may have no local IANA database. Use the release's own tzdata.
    r = docker(
        "run", "--rm", "--pull", "never", "--network", "none",
        "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
        "--user", "10002:10002", app, "python", "-IB", "-c",
        "import sys,zoneinfo; zoneinfo.ZoneInfo(sys.argv[1])", timezone,
        check=False, timeout=30,
    )
    need(r.returncode == 0, "timezone", "Check --timezone against the IANA list in Sources.")


def runtime_matches(c, role, cid):
    """Check effective role and mount settings, without reading container secrets."""
    fmt = (
        '{{.Image}}|{{.Config.User}}|{{.HostConfig.Privileged}}|{{.HostConfig.ReadonlyRootfs}}|'
        '{{json .HostConfig.CapDrop}}|{{json .HostConfig.SecurityOpt}}|{{json .HostConfig.PortBindings}}|'
        '{{range .Mounts}}{{.Type}},{{.Name}},{{.Destination}},{{.RW}};{{end}}'
    )
    raw = output("inspect", "--format", fmt, cid, check=False).split("|")
    if len(raw) != 8:
        return False
    image, user, privileged, readonly, drops, options, ports, mounts = raw
    spec = compose_config(c)["services"][role]
    if not image or image != output("image", "inspect", "--format", "{{.Id}}", spec["image"], check=False):
        return False
    if (user, privileged, readonly) != (spec["user"], "false", "true"):
        return False
    if "ALL" not in (json.loads(drops) or []) or not set(json.loads(options) or []) & {
        "no-new-privileges:true", "no-new-privileges"
    }:
        return False
    bindings = {"1609/tcp": [{"HostIp": "127.0.0.1", "HostPort": str(c["port"])}]} if role == API else {}
    if (json.loads(ports) or {}) != bindings:
        return False
    expected = set()
    for mount in spec["volumes"]:
        key, path, *mode = mount.split(":")
        expected.add(("volume", volumes(c)[key], path, true(mode != ["ro"])))
    actual = {tuple(row.split(",")) for row in mounts.split(";") if row and not row.startswith("tmpfs,")}
    return actual == expected


def read_status(c, rows=None):
    if rows is None:
        rows = owned(c)
    expected = set(ROLES) | ({AGENT} if c["remote"] else set())
    state = {
        role: (
            "running"
            if rows.get(role, {}).get("state") == "running"
            else "stopped"
            if role in rows
            else "missing"
        )
        for role in sorted(expected)
    }
    status = dict(services=state, ready=False, active=c["active"], remote=c["remote"], access=c["access"])
    if not c["active"] or state[API] != "running":
        return status
    if set(rows) != expected or not all(
        runtime_matches(c, role, rows[role]["cid"]) for role in expected
    ):
        status["drift"] = True
        return status
    # Query the expected API inside its own namespace. No credentials, redirects
    # to arbitrary host ports, provider calls or direct access to the state DB.
    probe = """import http.client,json
c=http.client.HTTPConnection("127.0.0.1",1609,timeout=4)
c.request("GET","/ready")
r=c.getresponse()
ready=r.status==200
r.read()
c.request("GET","/setup/api/status")
r=c.getresponse()
data=json.loads(r.read(8192))
print(json.dumps([ready,data]))"""
    result = docker("exec", rows[API]["cid"], "python", "-I", "-c", probe, check=False, timeout=12)
    if result.returncode:
        return status
    ready, summary = json.loads(result.stdout)
    need(
        summary.get("schema") == 1 and summary.get("managed") is True,
        "schema",
        "Expected a managed Chronicle API. Check the image revision.",
    )
    allowed = {
        "verified",
        "unavailable",
        "configured",
        "checking",
        "reauthorize",
        "off",
        "missing",
        "authorize",
        "mfa",
        "rate_limited",
    }
    status["sources"] = {
        name: value if value in allowed else "unknown"
        for name, value in summary["sources"].items()
        if name in SOURCES
    }
    status["selected"] = c["sources"]
    status["pending"] = [n for n in c["sources"] if status["sources"].get(n) != "verified"]
    status["restart_required"] = summary.get("restart_required") is True
    coach = summary.get("coach")
    status["coach"] = (
        coach
        if coach in {"starting", "off", "indexed", "empty", "stale", "deferred", "unavailable", "review"}
        else "unknown"
    )
    status["ready"] = ready is True and summary.get("worker") is True and state[WORKER] == "running"
    if status["ready"]:
        try:
            with socket.create_connection(("127.0.0.1", c["port"]), timeout=3):
                pass
        except OSError:
            status.update(ready=False, local_port="unreachable")
    return status


def wait_ready(c, timeout=100):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        health = read_status(c)
        if (
            health["ready"]
            and not health.get("restart_required")
            and health.get("coach") not in {"off", "starting", "unavailable", "stale", "unknown"}
        ):
            if not c["remote"] or probe(c):
                return health
        time.sleep(1.5)
    raise Problem("health_failed", "Check status and retry repair after addressing the failed component.")


def probe(c):
    if not c["remote"]:
        return False
    agent = owned(c).get(AGENT)
    if not agent or agent["state"] != "running":
        return False
    r = docker(
        "exec", agent["cid"], "python", "-IB", "/opt/chronicle/agent.py", "probe", timeout=25, check=False
    )
    expected = "query" if c["access"] == "read" else "query, preview, status, apply"
    enabled = r.stdout.decode(errors="ignore").strip().splitlines()
    if r.returncode != 0 or not enabled:
        return False
    # Delivery is also gated by the authenticated worker's Garmin setting.
    return enabled[-1] in (
        ["Enabled actions: " + expected, "Enabled actions: " + expected + ", garmin"]
        if c["access"] == "deliver"
        else ["Enabled actions: " + expected]
    )


def up(home, c, recreate=False):
    for key in compose_config(c)["volumes"]:
        volume(c, key)
    owned(c)
    compose(home, c, "config", "--quiet")
    compose(
        home,
        c,
        "up",
        "--detach",
        "--no-build",
        "--pull",
        "never",
        *(["--force-recreate"] if recreate else []),
        timeout=130,
    )
    return wait_ready(c)


def stop(home, c, remove=False):
    if owned(c):
        compose(home, c, "down" if remove else "stop", "--timeout", "25", timeout=120)
    need(
        not any(r["state"] == "running" for r in owned(c).values()),
        "busy",
        "Stop this installation's writers before continuing.",
    )


def save_config(home, c):
    atomic(home / "compose.yaml", compose_config(c))
    atomic(home / "install.json", c)
