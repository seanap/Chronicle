"""Narrow entry point for the independent, unprivileged Linux agent."""

import contextlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

HOME = Path("/var/lib/sentinelx")
IDENTITY = HOME / "identity.json"
HUB = "https://mcp.sentinelx.app"
PY = [sys.executable, "-IB"]
PROFILE = os.environ.get("CHRONICLE_SENTINEL_PROFILE", "read")
CORE = [
    *PY,
    "-m",
    "sentinelx_core",
    "--config",
    f"/etc/sentinelx/{PROFILE}.yaml",
    "--identity",
    str(IDENTITY),
    "--hub",
    HUB,
    "--log-level",
    "ERROR",
]


def enrollment():
    """Only a private stdin pipe can reach the vendor's one-time enrollment helper."""
    if IDENTITY.exists():
        return 0
    params = json.loads(sys.stdin.buffer.read(16385))
    if not re.fullmatch(r"chronicle-[a-f0-9]{12}", params["host"]):
        return 2
    token = params["token"]
    if (
        not isinstance(token, str)
        or not token.isascii()
        or not 1 <= len(token) <= 15000
        or any(c.isspace() for c in token)
    ):
        return 2
    temp = HOME / "enrolling.tmp"
    env = {"HOME": str(HOME), "PATH": os.environ["PATH"]}
    env["SENTINELX_ENROLL_TOKEN" if token.count(".") == 2 else "SENTINELX_ENROLL_CODE"] = token
    try:
        subprocess.run(
            [
                *PY,
                "/opt/chronicle/enroll.py",
                "--hub",
                HUB,
                "--host-id",
                params["host"],
                "--output",
                str(temp),
            ],
            env=env,
            timeout=60,
            check=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if json.loads(temp.read_text())["host_id"] != params["host"]:
            return 2
        temp.replace(IDENTITY)
        return 0
    finally:
        temp.unlink(missing_ok=True)


def main():
    os.umask(0o077)
    if PROFILE not in ("read", "plan", "deliver") or os.getuid() != 10001 or len(sys.argv) != 2:
        return 2
    mode = sys.argv[1]
    if mode == "enroll":
        return enrollment()
    check = [*PY, "/opt/chronicle/check_policy.py"]
    if mode == "probe":
        return subprocess.run([*check, "--probe"], timeout=20).returncode
    if mode == "enrolled":
        return 0 if IDENTITY.is_file() else 3
    if mode == "verify":
        if not IDENTITY.is_file():
            return 3
        return subprocess.run(
            [*CORE, "--verify-enrollment"], timeout=35, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        ).returncode
    if mode != "serve" or not IDENTITY.is_file():
        return 2
    subprocess.run(check, check=True)
    os.execv(CORE[0], CORE)


if __name__ == "__main__":
    with contextlib.suppress(Exception):
        raise SystemExit(main())
    raise SystemExit("SentinelX operation could not complete.")
