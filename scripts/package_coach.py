"""Package Chronicle instructions and optionally the owner's HTTPS MCP endpoint."""

import argparse
import json
import re
import zipfile
from pathlib import Path
from urllib.parse import urlsplit

BASE = Path(__file__).resolve().parents[1] / "ai" / "chronicle-api"
INCLUDE = ("plugin.json", "skills/chronicle-api/SKILL.md", "skills/chronicle-api/references/queries.md")


def mcp(origin):
    url = urlsplit(origin)
    if (
        not origin.startswith("https://")
        or not url.hostname
        or "." not in url.hostname
        or url.username is not None
        or url.password is not None
        or url.query
        or url.fragment
        or url.path not in ("", "/")
        or url.netloc != url.hostname
        or not re.fullmatch(r"[a-z0-9][a-z0-9.-]{1,250}[a-z0-9]", url.hostname)
        or origin.rstrip("/") != "https://" + url.netloc
    ):
        raise ValueError("Enter only a lowercase HTTPS origin on the standard port")
    origin = "https://" + url.netloc
    # The portable 1.0 server schema accepts type, url and headers only.
    # Chronicle advertises OAuth metadata and allowed scopes over HTTPS.
    return {
        "$schema": "https://agent-plugins.org/schemas/1.0.0/mcp.schema.json",
        "mcpServers": {"chronicle": {"type": "streamable-http", "url": origin + "/mcp"}},
    }


def package(target, origin=None):
    files = {name: (BASE / name).read_bytes() for name in INCLUDE}
    if origin:
        files["mcp.json"] = json.dumps(mcp(origin), indent=2).encode()
    if target.suffix.lower() != ".zip":
        raise ValueError("Choose a new .zip file")
    with zipfile.ZipFile(target, "x") as archive:
        for name, content in files.items():
            info = zipfile.ZipInfo(name, date_time=(2026, 1, 1, 0, 0, 0))
            info.external_attr = 0o100644 << 16
            archive.writestr(info, content, compress_type=zipfile.ZIP_DEFLATED)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("output", type=Path)
    p.add_argument("--origin", help="Dedicated HTTPS origin for Chronicle, no path or credentials")
    args = p.parse_args()
    package(args.output, args.origin)
    print(
        "Packaged skill and Chronicle MCP configuration."
        if args.origin
        else "Packaged instructions only. Use with your existing SentinelX connection."
    )
