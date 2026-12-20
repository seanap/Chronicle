"""Read-only health and authenticated query check for the running API container."""

import argparse
import datetime as dt
import json
import os
from http.client import HTTPConnection, HTTPException

from chronicle.config import Settings

from .fit import TZ
from .store import VERSION, compact


def probe(settings, *, require_data=False):
    port = int(os.getenv("API_PORT", "1609"))
    key = settings.agent_control_read_api_key
    if not key:
        raise RuntimeError("configure the Chronicle read key")

    def http(payload=None):
        connection = HTTPConnection("127.0.0.1", port, timeout=12)
        try:
            if payload is None:
                connection.request("GET", "/ready")
            else:
                connection.request(
                    "POST",
                    "/agent-control/coach/query",
                    body=compact(payload).encode(),
                    headers={"Content-Type": "application/json", "X-Chronicle-Agent-Key": key},
                )
            response = connection.getresponse()
            if response.status != 200:
                stage = "readiness" if payload is None else payload["op"]
                raise RuntimeError(f"{stage} returned HTTP {response.status}")
            if payload is None:
                return None
            raw = response.read(8193)
            if len(raw) > 8192 or response.getheader("Cache-Control") != "no-store":
                raise RuntimeError("unexpected response policy or size")
            body = json.loads(raw)
            if body.get("version") != VERSION:
                raise RuntimeError("API and container versions differ")
            return body["data"]
        finally:
            connection.close()

    http()
    caps = http({"op": "capabilities"})
    if not {"coverage", "load", "plan", "dashboard", "history", "matched"} <= set(caps["operations"]):
        raise RuntimeError("required query operations missing")
    today = dt.datetime.now(TZ).date()
    status = http({"op": "coverage", "date": str(today), "since": str(today - dt.timedelta(days=6))})
    if not status.get("last_scan"):
        raise RuntimeError("index has not completed its first scan")
    age = dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(status["last_scan"])
    if not -60 <= age.total_seconds() <= 900:
        raise RuntimeError("index heartbeat is stale")
    recent = http({"op": "recent", "limit": 1})
    available = isinstance(recent, list) and bool(recent)
    if available:
        fields = http({"op": "fields", "id": recent[0]["id"]})
        if not fields.get("result", {}).get("samples"):
            raise RuntimeError("indexed activity cannot be read")
    if require_data and not available:
        raise RuntimeError("no indexed running data yet")
    return dict(
        api="ready",
        coach=VERSION,
        operations=len(caps["operations"]),
        index="current",
        has_readable_run=available,
        coverage_7d=status["coverage"],
        missing_7d=status["missing"],
        failed_imports=status["failed_imports"],
        failed_downloads_7d=status["failed_downloads"],
        review_required=status["review_required"],
        inventory_failed=status["inventory_failed"],
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--require-data", action="store_true", help="Also require one readable FIT run")
    args = parser.parse_args()
    try:
        print(compact(probe(Settings.from_env(), require_data=args.require_data)))
    except RuntimeError as exc:
        raise SystemExit(f"Check failed. {exc}") from None
    except (OSError, HTTPException, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise SystemExit(
            f"Check failed ({type(exc).__name__}). Inspect API readiness and configuration."
        ) from None
