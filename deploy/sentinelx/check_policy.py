"""Run with the dedicated SentinelX interpreter before every agent start."""

import argparse
import asyncio
import os
from importlib.metadata import version
from pathlib import Path

from sentinelx_core.executor import Executor
from sentinelx_core.handlers import build_registry
from sentinelx_core.policy import Policy

EXPECTED = {"ping", "help", "capabilities", "state", "local_api"}
COACH = {"query", "preview", "status", "apply", "garmin"}
SOCKET = "/var/lib/chronicle-coach/coach.sock"


def profile():
    # The Linux system service retains its existing policy. Containers select a
    # root-owned, prebuilt subset and cannot modify it at runtime.
    mode = os.getenv("CHRONICLE_SENTINEL_PROFILE")
    if not mode:
        return Path("/etc/sentinelx/config.yaml"), COACH
    chosen = {"read": {"query"}, "plan": COACH - {"garmin"}, "deliver": COACH}
    if mode not in chosen:
        raise SystemExit("Unknown agent profile")
    return Path("/etc/sentinelx") / (mode + ".yaml"), chosen[mode]


def verify(path, target=SOCKET, *, actions=None):
    if actions is None:
        actions = COACH
    if (version("sentinelx-cloud-core"), version("sentinelx-cloud-protocol")) != ("0.23.65", "1.13.5"):
        raise SystemExit("Unreviewed agent or protocol version")
    if not path.is_file() or path.is_symlink():
        raise SystemExit("Missing or redirected policy")
    policy = Policy.from_file(path)
    registry = build_registry(config_path=path, policy=policy)
    if (
        set(registry) != EXPECTED
        or set(Executor(config_path=path).capability_names()) != EXPECTED | {"opaque_ref"}
        or policy.effective_exec_mode != "strict"
        or policy.allowed_commands
        or policy.file_ops_paths
        or policy.services
        or policy.locations
        or policy.playbooks
        or set(policy.local_apis) != {"chronicle"}
    ):
        raise SystemExit("Refusing expanded or incomplete agent permissions")
    endpoint = policy.local_apis["chronicle"]
    if (
        endpoint.transport != "unix"
        or endpoint.protocol != "jsonrpc"
        or endpoint.path != target
        or endpoint.run_as
        or endpoint.compatibility
        or set(endpoint.actions) != actions
        or any(a.method != "chronicle." + k or a.select for k, a in endpoint.actions.items())
    ):
        raise SystemExit("Refusing unexpected endpoint or action")
    if "preview" in actions:
        schema = endpoint.actions["preview"].params_schema or {}
        fields = {"date_local", "planned_miles", "workout_code", "workout", "templates",
                  "calendar", "change", "ordinal", "replacement", "to_date"}
        if set(schema.get("properties", {})) != fields or schema.get("required") or len(schema.get("oneOf", [])) != 3:
            raise SystemExit("Outdated Chronicle preview policy. Install the matching release policy.")
        if "authorization" not in endpoint.actions["apply"].params_schema["properties"]:
            raise SystemExit("Outdated Chronicle approval policy")
    return registry["local_api"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--probe", action="store_true", help="Verify the live worker without printing data")
    args = parser.parse_args()
    path, actions = profile()
    if os.geteuid() == 0 or any(
        p.stat().st_uid or p.stat().st_mode & 0o022 or os.access(p, os.W_OK) for p in (path, path.parent)
    ):
        raise SystemExit("Run as a dedicated user with a root-controlled policy")
    handler = verify(path, actions=actions)
    print("Verified agent operations:", ", ".join(sorted(EXPECTED)))
    if args.probe:
        reply = asyncio.run(
            handler(
                {
                    "operation": "call",
                    "endpoint": "chronicle",
                    "action": "query",
                    "params": {"op": "capabilities"},
                }
            )
        )
        ops = reply.get("result", {}).get("data", {}).get("operations", [])
        if not reply.get("ok") or not {"brief", "progress", "hill_history", "peak"} <= set(ops):
            raise SystemExit("Chronicle Coach unavailable or outdated. Check worker, mount and uid.")
        actual = set(reply["result"]["data"]["actions"])
        if not actual <= actions or not actions - {"garmin"} <= actual:
            raise SystemExit("Worker and agent action profiles differ")
        print(f"Verified Coach query via SentinelX ({len(ops)} operations)")
        print("Enabled actions:", ", ".join(reply["result"]["data"]["actions"]))


if __name__ == "__main__":
    main()
