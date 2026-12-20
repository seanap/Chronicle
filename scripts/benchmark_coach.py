"""Local, synthetic end-to-end timings. Run from the checkout with python -m scripts.benchmark_coach."""

import argparse
import datetime as dt
import json
import math
import os
import statistics
import time
from contextlib import closing
from pathlib import Path

from coach_service import store
from coach_service.engine import capabilities
from tests.coach_support import START, fit
from tests.test_coach_mcp import READ_KEY, OwnerConsent

END = dt.date(2025, 1, 15)
DAY = dt.timedelta(days=1)


def questions():
    end = str(END)
    earlier = str(END - 6 * DAY)
    run = str(START)
    return [
        ("manifest", dict(op="capabilities")),
        ("last-three", dict(op="recent", limit=3, date=end)),
        ("source-coverage", dict(op="coverage", since=earlier, date=end)),
        ("rolling-week", dict(op="week", date=end)),
        (
            "compare-weeks",
            dict(op="compare", queries=[dict(op="week", date=str(END - n * DAY)) for n in [0, 7]]),
        ),
        ("dashboard", dict(op="dashboard", date=end, days=28)),
        ("lap-timing", dict(op="laps", id=run, limit=3)),
        ("hill-repeats", dict(op="hills", id=run, duration=20)),
        (
            "mechanics",
            dict(op="window", id=run, a=90, b=120, cols=["spm", "step", "gct", "balance", "vr"]),
        ),
        ("short-peaks", dict(op="reps", id=run, duration=20, starts=[60, 180], sensitivity=True)),
        ("speed-lag", dict(op="samples", id=run, a=58, b=83, cols=["speed", "W"])),
        ("power-curve", dict(op="curve", id=run, by="W", seconds=[5, 20, 60, 180, 300])),
        ("rolling-mile", dict(op="mile", id=run, cols=["W", "spm", "gct"])),
        (
            "grade-aggregate",
            dict(
                op="aggregate",
                date=end,
                since=str(END - 27 * DAY),
                block_s=30,
                filters={"grade_pct": [3, 5], "hr": [140, 160]},
                cols=["W", "W_per_bpm", "spm", "gct", "step"],
            ),
        ),
        (
            "mile-history",
            dict(
                op="compare",
                queries=[
                    dict(op="history", days=n, date=end, distance_m=1609.344) for n in (28, 90, 365, 0)
                ],
            ),
        ),
        ("all-time-20", dict(op="history", days=0, date=end, seconds=20, by="m")),
        ("exposure", dict(op="load", date=end)),
        ("drift", dict(op="fitness", id=run, warmup_s=120, lag_s=10)),
        (
            "same-section",
            dict(
                op="matched",
                segments=[{"id": str(START - n * 86400), "a": 60, "b": 360} for n in (1, 0)],
            ),
        ),
        ("sensor-inventory", dict(op="fields", id=run)),
    ]


def seed(state, runs, seconds):
    root = state / "coach" / "inbox"
    root.mkdir(parents=True)
    start = time.monotonic()
    records = []
    with closing(store.db(root.parent / "coach.db")) as index:
        for n in range(runs):
            path = root / f"synthetic-{n}.fit"
            path.write_bytes(
                fit(
                    start=START - 86400 * n,
                    seconds=seconds,
                    gps=True,
                    repeats=(60, 180, 300, 420, 540),
                    power=300 + n % 20,
                )
            )
            meta = store.ingest(index, path)
            records.append(
                dict(
                    date=meta["date"],
                    start_date_local=meta["start"],
                    raw_type="Run",
                    moving_time=seconds,
                    distance=meta["m"],
                    elevation_gain=meta["gain"],
                )
            )
            if (n + 1) % 200 == 0:
                print(json.dumps({"synthetic_runs": n + 1}), flush=True)
        with index:
            store.set_value(index, "last_scan", int(time.time()))
    (state / "dashboard_data.json").write_text(json.dumps({"activities": records}), encoding="utf8")
    print(
        json.dumps(
            dict(
                runs=runs,
                samples=runs * (seconds + 1),
                decoder=capabilities()["decoder"],
                build_seconds=round(time.monotonic() - start, 2),
                index_bytes=(root.parent / "coach.db").stat().st_size,
            )
        ),
        flush=True,
    )


def summary(values):
    ordered = sorted(values)
    return {
        "median": round(statistics.median(ordered), 2),
        "p95": round(ordered[math.ceil(len(values) * 0.95) - 1], 2),
        "max": round(max(values), 2),
    }


def bench(owner, token, repeats):
    for transport in ("REST", "MCP"):
        sizes = []
        times = []
        requests = []
        for _ in range(repeats):
            for name, query in questions():
                start = time.perf_counter()
                if transport == "MCP":
                    response = owner.mcp(
                        token, "tools/call", {"name": "chronicle_query", "arguments": query}
                    )
                else:
                    response = owner.client.post(
                        "/agent-control/coach/query",
                        json=query,
                        headers={"X-Chronicle-Agent-Key": READ_KEY},
                    )
                elapsed = (time.perf_counter() - start) * 1000
                if response.status_code != 200:
                    raise AssertionError(f"{name}: status {response.status_code}")
                data = response.get_json()
                if transport == "MCP":
                    if data.get("error") or data["result"]["isError"]:
                        raise AssertionError(f"{name}: tool error")
                    data = json.loads(data["result"]["content"][0]["text"])
                result = data["data"]

                def validate(value):
                    if isinstance(value, dict):
                        if "error" in value:
                            raise AssertionError(f"{name}: query returned an error")
                        for child in value.values():
                            validate(child)
                    elif isinstance(value, list):
                        for child in value:
                            validate(child)

                validate(result)
                if name == "mile-history" and result[-1]["usable"] != result[-1]["runs"]:
                    raise AssertionError("incomplete synthetic history")
                if name == "same-section" and result["paired"] != 10:
                    raise AssertionError("expected 10 matched blocks")
                if len(response.data) > 8192:
                    raise AssertionError(f"{name}: large response")
                if len(sizes) < 20:
                    print(
                        json.dumps(
                            dict(
                                transport=transport,
                                question=name,
                                response_bytes=len(response.data),
                                elapsed_ms=round(elapsed, 2),
                            )
                        ),
                        flush=True,
                    )
                sizes.append(len(response.data))
                requests.append(response.request.content_length)
                times.append(elapsed)
        print(
            json.dumps(
                dict(
                    transport=transport,
                    queries=len(questions()),
                    calls=len(sizes),
                    request_bytes=summary(requests),
                    response_bytes=summary(sizes),
                    elapsed_ms=summary(times),
                    under_2048=sum(x < 2048 for x in sizes),
                    total_response_bytes=sum(sizes),
                )
            ),
            flush=True,
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=int, default=1100)
    parser.add_argument("--seconds", type=int, default=1800)
    parser.add_argument("--repeat", type=int, default=3)
    args = parser.parse_args()
    if not (2 <= args.runs <= 5000 and 600 <= args.seconds <= 5400 and 1 <= args.repeat <= 25):
        parser.error("runs 2-5000, seconds 600-5400, repeat 1-25")
    owner = OwnerConsent()
    try:
        owner.setUp()
        seed(Path(os.environ["STATE_DIR"]), args.runs, args.seconds)
        token = owner.exchange(owner.code()).get_json()["access_token"]
        bench(owner, token, args.repeat)
    finally:
        owner.doCleanups()


if __name__ == "__main__":
    main()
