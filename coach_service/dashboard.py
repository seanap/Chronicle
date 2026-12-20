"""Read-only projections of Chronicle's cached dashboard, independent of FIT."""

import datetime as dt
import math
import statistics

SPORTS = ("running", "strength", "elliptical", "other")
PARTS = {"day": (0, 24), "morning": (0, 12), "afternoon": (12, 18), "evening": (18, 24)}
DASHBOARD_OPS = {
    "dashboard": {"date", "days", "limit"},
    "brief": {"date", "part"},
    "timeline": {"date", "days", "group_by", "sport", "offset", "limit"},
}
DASHBOARD_GUIDE = {
    "brief": "Runs on exactly date (default today). part = day, morning (00–12), afternoon (12–18) or evening (18–24), local hour.",
    "dashboard": "Through date, days 1–366 (default 7), sport totals plus limit 0–15 (default 3) latest activities.",
    "timeline": "Through date, days 1–3650 (default 90). group_by week (Monday), month or year. sport running (default), strength, elliptical or other. Newest first, offset 0+, limit 1–16.",
}


def _integer(n, low, high):
    if type(n) is not int or not low <= n <= high:
        raise ValueError()
    return n


def _number(n):
    return round(n, 3) if type(n) in (int, float) and math.isfinite(n) else None


def _timestamp(value):
    if isinstance(value, str):
        try:
            return dt.datetime.fromisoformat(value).isoformat(timespec="seconds")
        except ValueError:
            pass
    return None


def _sport(item):
    kind = str(item.get("raw_type") or item.get("type") or "").lower()
    if kind in ("run", "trailrun", "virtualrun", "treadmillrun", "running"):
        return "running"
    if kind in ("weighttraining", "strengthtraining"):
        return "strength"
    if kind == "elliptical":
        return kind
    return "other"


def _project(row):
    start = _timestamp(row.get("start_date_local"))
    stamp = dt.date.fromisoformat(row["date"])
    hour = row.get("hour")
    clock = start[11:16] if start else None
    if start:
        hour = int(start[11:13])
    return {
        "date": str(stamp),
        "time": clock,
        "hour": hour if type(hour) is int and 0 <= hour < 24 else None,
        "sport": _sport(row),
        **{
            key: _number(row.get(field))
            for key, field in (
                ("m", "distance"),
                ("moving_s", "moving_time"),
                ("gain_m", "elevation_gain"),
                ("efficiency", "avg_efficiency_factor"),
                ("fitness", "avg_fitness"),
                ("fatigue", "avg_fatigue"),
            )
        },
    }


def _pace(m, seconds):
    return round(seconds * 1609.344 / m, 1) if m and m > 0 and seconds and seconds > 0 else None


def _rollup(rows):
    def total(key):
        if rows and all(r[key] is not None for r in rows):
            return _number(sum(r[key] for r in rows))
        return None

    m, s = total("m"), total("moving_s")
    return dict(n=len(rows), m=m, time_s=s, gain_m=total("gain_m"), moving_pace_s_mi=_pace(m, s))


def _recent(rows, limit):
    return [
        {
            **{k: v for k, v in r.items() if k != "hour" and v is not None},
            "moving_pace_s_mi": _pace(r["m"], r["moving_s"]),
        }
        for r in rows[:limit]
    ]


def _timeline(rows, q):
    group = q.get("group_by", "week")
    sport = q.get("sport", "running")
    if group not in ("week", "month", "year") or sport not in SPORTS:
        raise ValueError()
    offset = _integer(q.get("offset", 0), 0, 3650)
    limit = _integer(q.get("limit", 8), 1, 16)
    groups = {}
    for row in rows:
        if row["sport"] != sport:
            continue
        d = dt.date.fromisoformat(row["date"])
        key = (
            str(d - dt.timedelta(days=d.weekday()))
            if group == "week"
            else str(d)[: 7 if group == "month" else 4]
        )
        groups.setdefault(key, []).append(row)
    periods = []
    for key, items in groups.items():
        distances = [r["m"] for r in items if r["m"] is not None]
        data = dict(period=key, **_rollup(items), longest_m=max(distances, default=None))
        for col in ("efficiency", "fitness", "fatigue"):
            values = [r[col] for r in items if r[col] is not None]
            if values:
                data[col] = _number(statistics.median(values))
                data[col + "_n"] = len(values)
        periods.append(data)

    def best(col):
        item = max((r for r in periods if r.get(col) is not None), key=lambda r: r[col], default=None)
        return {"period": item["period"], "value": item[col]} if item else None

    return dict(
        sport=sport,
        group_by=group,
        offset=offset,
        groups=len(periods),
        periods=periods[offset : offset + limit],
        highest_recorded_m=best("m"),
        highest_median_fitness=best("fitness"),
        method="Calendar groups clipped to requested range. Only observed groups. Optional Intervals.icu metrics are activity medians with counts. Fitness is a model estimate.",
    )


def report(payload, q, end):
    """No file or provider access. Never pass through raw activities, labels, IDs or URLs."""
    op = q["op"]
    if op not in DASHBOARD_OPS or set(q) - DASHBOARD_OPS[op] - {"op"}:
        raise ValueError()
    days = _integer(
        q.get("days", {"brief": 1, "timeline": 90, "dashboard": 7}[op]),
        1,
        3650 if op == "timeline" else 366,
    )
    first = end - dt.timedelta(days=days - 1)
    part = q.get("part", "day")
    if part not in PARTS:
        raise ValueError()
    result = dict(
        source="Chronicle dashboard (Strava cache)",
        coverage="unverified",
        range=[str(first), str(end)],
        checked=_timestamp(payload.get("validated_at")) or _timestamp(payload.get("generated_at")),
    )
    raw = payload.get("activities")
    if not isinstance(raw, list):
        return {**result, "coverage": "unknown", "error": "cache unavailable"}
    rows = []
    skipped = 0
    for item in raw:
        try:
            if not isinstance(item, dict) or not isinstance(item.get("date"), str):
                raise ValueError()
            if str(first) <= item["date"] <= str(end):
                rows.append(_project(item))
        except (KeyError, TypeError, ValueError, OverflowError):
            skipped += 1
    if skipped:
        result["invalid_rows"] = skipped
    rows.sort(key=lambda r: (r["date"], r["time"] or ""), reverse=True)
    if op == "timeline":
        return {**result, **_timeline(rows, q)}
    if op == "brief":
        low, high = PARTS[part]
        runs = [r for r in rows if r["sport"] == "running"]
        selected = [
            r for r in runs if part == "day" or (r["hour"] is not None and low <= r["hour"] < high)
        ]
        return {
            **result,
            "part": part,
            "unplaced": sum(r["hour"] is None for r in runs),
            "n": len(selected),
            "runs": _recent(selected, 5),
            "note": "First five by latest start. No entry does not prove rest. Optional Intervals.icu averages.",
        }
    result["sports"] = {sport: _rollup([r for r in rows if r["sport"] == sport]) for sport in SPORTS}
    limit = _integer(q.get("limit", 3), 0, 15)
    if limit:
        result["recent"] = _recent(rows, limit)
        result["metrics_source"] = "Chronicle dashboard, optional Intervals.icu averages"
    return result
