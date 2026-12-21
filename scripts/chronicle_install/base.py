"""Operate one private Chronicle installation with Python's standard library.

Read-only inspection is also safe in a checkout used by an existing Dockge
stack. Never interpret an operator's Compose file or import their .env.
"""

from __future__ import annotations

import contextlib
import json
import os
import platform
import re
import secrets
import shutil
import socket
import subprocess
import sys
from pathlib import Path

REPO = "seanap/chronicle"
SCHEMA = 1
SOURCES = ("strava", "garmin", "intervals", "smashrun", "weather", "crono")
LABEL = "org.chronicle.owner"
WORKER = "chronicle-worker"
API = "chronicle-api"
AGENT = "chronicle-sentinel"
ROLES = (WORKER, API)
HUB = "https://mcp.sentinelx.app"
ROOT = Path(__file__).resolve().parents[2]
IMAGE = r"seanap/chronicle@sha256:[0-9a-f]{64}"
CANDIDATE = r"chronicle-(candidate|sentinel):[a-z0-9][a-z0-9_.-]{0,60}"
ACTIONS = (
    "doctor",
    "status",
    "install",
    "resume",
    "sources",
    "verify",
    "repair",
    "access",
    "connect",
    "disconnect",
    "backup",
    "restore",
    "update",
    "rollback",
    "uninstall",
    "diagnostics",
)


class Problem(Exception):
    def __init__(self, code, action, **fields):
        self.details = dict(code=code, next=action, **fields)
        super().__init__(code)


def need(ok, code, action, **fields):
    if not ok:
        raise Problem(code, action, **fields)


def command(args, *, timeout=30, input=None, stdout=subprocess.PIPE, check=True, cwd=None):
    # Never log argv, stderr, process environment, or provider payloads.
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.upper().startswith("COMPOSE_")
        and k.upper() not in {"DOCKER_DEFAULT_PLATFORM", "DOCKER_CLI_HINTS"}
    }
    env["COMPOSE_DISABLE_ENV_FILE"] = "true"
    try:
        stream = hasattr(input, "fileno")
        proc = subprocess.run(
            args,
            input=None if stream else input,
            stdin=input if stream else subprocess.DEVNULL if input is None else None,
            stdout=stdout,
            stderr=subprocess.PIPE,
            cwd=cwd,
            env=env,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        raise Problem("timeout", "Inspect status before retrying. A pull may still be running.")
    except (OSError, ValueError):
        raise Problem("prerequisite", "Check the executable, directory and permissions.")
    if check and proc.returncode:
        raise Problem("command_failed", "Run doctor and check this project's storage and Docker access.")
    return proc


def docker(*args, **kwargs):
    return command(["docker", *args], **kwargs)


def output(*args, **kwargs):
    return docker(*args, **kwargs).stdout.decode("utf-8").strip()


def default_home():
    if sys.platform == "win32":
        return Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local")) / "Chronicle"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "Chronicle"
    return Path.home() / ".local" / "share" / "chronicle"


def architecture(machine):
    return {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64"}.get(
        machine.lower(), "unknown"
    )


def port_free(port):
    try:
        with socket.socket() as sock:
            if sys.platform == "win32":
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            sock.bind(("127.0.0.1", port))
        return True
    except OSError:
        return False


def host_info(home, port):
    machine = platform.machine()
    info = dict(
        os=platform.system(),
        arch=architecture(machine),
        python=f"{sys.version_info.major}.{sys.version_info.minor}",
        docker_cli=bool(shutil.which("docker")),
        port=port,
        port_available=port_free(port),
    )
    if sys.platform == "win32":
        info["arch"] = architecture(os.environ.get("PROCESSOR_ARCHITEW6432", machine))
        info["windows_11_or_newer"] = sys.getwindowsversion().build >= 22000
        if shutil.which("wsl"):
            r = command(["wsl", "--version"], timeout=8, check=False)
            v = re.search(rb"\d+\.\d+\.\d+", r.stdout.replace(b"\0", b""))
            info["wsl"] = v[0].decode() if v else "check"
        else:
            info["wsl"] = "missing"
        if shutil.which("powershell.exe"):
            probe = command(
                [
                    "powershell.exe",
                    "-NoProfile",
                    "-NonInteractive",
                    "-Command",
                    "(Get-CimInstance Win32_ComputerSystem).HypervisorPresent -or "
                    "(Get-CimInstance Win32_Processor | Select-Object -First 1).VirtualizationFirmwareEnabled",
                ],
                timeout=12,
                check=False,
            )
            info["virtualization"] = {b"true": "available", b"false": "check_firmware"}.get(
                probe.stdout.strip().lower(), "unknown"
            )
    if sys.platform == "darwin":
        for key in ("hw.optional.arm64", "kern.hv_support"):
            val = command(["/usr/sbin/sysctl", "-n", key], check=False).stdout.strip()
            if key == "hw.optional.arm64" and val == b"1":
                info["arch"] = "arm64"
            elif key == "kern.hv_support":
                info["virtualization"] = "available" if val == b"1" else "check_hypervisor"
        info["macos"] = ".".join(platform.mac_ver()[0].split(".")[:2])
    if sys.platform.startswith("linux"):
        info["wsl2"] = "microsoft" in platform.release().lower()
    parent = home
    while not parent.exists() and parent != parent.parent:
        parent = parent.parent
    info["home_writable"] = parent.is_dir() and os.access(parent, os.W_OK)
    info["free_gib"] = shutil.disk_usage(parent).free // (1 << 30)
    return info


def engine():
    need(
        shutil.which("docker"),
        "docker_missing",
        "Install Docker Desktop or Linux Docker Engine with Compose. See docs/INSTALL.md.",
    )
    endpoint = os.getenv("DOCKER_HOST")
    if not endpoint or os.getenv("DOCKER_CONTEXT"):
        endpoint = output(
            "context", "inspect", "--format", '{{(index .Endpoints "docker").Host}}', check=False
        )
    need(
        endpoint.startswith(("unix:///", "npipe://")),
        "context",
        "Choose a local Docker context. For a remote server, run the installer there.",
    )
    need(
        not os.getenv("DOCKER_HOST") or not os.getenv("DOCKER_CONTEXT"),
        "context",
        "Resolve conflicting Docker environment overrides.",
    )
    raw = output(
        "info",
        "--format",
        "{{.OSType}}|{{.Architecture}}|{{.ServerVersion}}|{{.MemTotal}}|{{.NCPU}}",
        check=False,
        timeout=20,
    ).split("|")
    need(
        len(raw) == 5,
        "docker_offline",
        "Start Docker, confirm access to its local socket, then retry doctor.",
    )
    os_type, machine, version, mem, cpu = raw
    need(
        os_type == "linux" and architecture(machine) != "unknown",
        "platform",
        "Select Linux containers on an AMD64 or ARM64 engine.",
    )
    compose = output("compose", "version", "--short", check=False).lstrip("v")
    need(
        re.fullmatch(r"\d+\.\d+\.\d+[-.\w]*", compose) and int(compose.split(".")[0]) >= 2,
        "compose_missing",
        "Install the Compose v2 plugin or newer.",
    )
    need(re.match(r"\d+\.\d+", version), "docker_version", "Check Docker Engine version.")
    return dict(
        engine=version.split("-")[0],
        compose=compose,
        arch=architecture(machine),
        memory_mib=int(mem) >> 20,
        cpus=int(cpu),
    )


def containers():
    # Do not collect env, user labels, raw error messages or unrelated service details.
    fields = [".ID", ".Image", ".Names", ".State"] + [
        '.Label "' + x + '"' for x in ("com.docker.compose.project", "com.docker.compose.service", LABEL)
    ]
    raw = output("ps", "-a", "--no-trunc", "--format", "|".join("{{" + x + "}}" for x in fields))
    rows = []
    for row in raw.splitlines():
        v = row.split("|")
        if len(v) != 7:
            continue
        cid, image, name, state, project, role, owner = v
        if (
            role in ROLES + (AGENT,)
            or owner
            or name in ROLES
            or re.match(r"^(?:docker\.io/)?seanap/chronicle(?:$|[:@])", image)
        ):
            rows.append(dict(cid=cid, state=state, role=role, project=project, owner=owner))
    return rows


def atomic(path, data):
    tmp = path.with_name("." + path.name + "." + secrets.token_hex(6))
    with tmp.open("x", encoding="utf-8") as stream:
        json.dump(data, stream, indent=2, sort_keys=True)
        stream.flush()
        os.fsync(stream.fileno())
    tmp.replace(path)


def read_file(path):
    need(
        not path.is_symlink() and path.is_file() and path.stat().st_size < 65536,
        "metadata",
        "Check the private installation record and ownership.",
    )
    return json.loads(path.read_text(encoding="utf-8"))


def validate(config, local=False):
    required = {
        "schema",
        "project",
        "app",
        "agent",
        "volume",
        "port",
        "sources",
        "remote",
        "access",
        "descriptions",
        "tz",
        "active",
        "identity",
    }
    ok = isinstance(config, dict) and set(config) == required and config["schema"] == SCHEMA
    need(ok, "metadata", "Use the installer matching this release.")
    c = config
    ok = (
        re.fullmatch("chronicle-[a-f0-9]{12}", c["project"])
        and re.fullmatch("[a-f0-9]{12}", c["volume"])
        and re.fullmatch("[a-f0-9]{12}", c["identity"])
        and type(c["port"]) == int
        and 1024 <= c["port"] <= 65535
        and all(type(c[k]) is bool for k in ("remote", "descriptions", "active"))
        and c["access"] in {"read", "plan", "deliver"}
        and isinstance(c["sources"], list)
        and set(c["sources"]) <= set(SOURCES)
        and re.fullmatch(r"[a-zA-Z0-9_+/-]{1,80}", c["tz"])
        and ".." not in c["tz"]
        and not c["tz"].startswith("/")
    )
    for field, role in (("app", "candidate"), ("agent", "sentinel")):
        ref = c[field]
        if field == "agent" and ref is None and not c["remote"]:
            continue
        ok = ok and (
            re.fullmatch(IMAGE, ref)
            or local
            and re.fullmatch(CANDIDATE, ref)
            and ref.startswith("chronicle-" + role + ":")
        )
    need(ok, "metadata", "Unexpected installation record. Check its version and restore a verified copy.")
    return c


def install_home(path, create=False):
    home = path.expanduser().absolute()
    for part in [home, *home.parents]:
        need(
            not part.is_symlink() and not getattr(part, "is_junction", lambda: False)(),
            "redirected_home",
            "Choose a real private directory without links.",
        )
    home = home.resolve()
    need(
        home != ROOT and ROOT not in home.parents and home != Path.home().resolve() and home != home.parent,
        "home",
        "Choose a dedicated private directory outside this checkout.",
    )
    if create:
        home.mkdir(mode=0o700, parents=True, exist_ok=True)
    if home.exists():
        need(home.is_dir(), "home", "Choose an installation directory.")
        if os.name != "nt":
            need(
                home.stat().st_uid == os.geteuid() and not home.stat().st_mode & 0o077,
                "permissions",
                "Use an owner-only directory with mode 0700.",
            )
    return home


@contextlib.contextmanager
def exclusive(home):
    lock = home / ".lock"
    need(not lock.is_symlink(), "lock", "Check installation lock ownership.")
    with lock.open("a+b") as fd:
        try:
            if os.name == "nt":
                import msvcrt

                fd.seek(0)
                msvcrt.locking(fd.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise Problem("busy", "Another installer is running. Wait and check status.")
        yield
