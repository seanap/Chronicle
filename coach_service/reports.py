"""Compact, reusable running reports that retain dates, evidence and uncertainty."""

import datetime as dt
import json
import statistics
from collections import Counter

from .analysis import _annotations, _confounders, _profile, _same_route, _separation
from .dashboard import PARTS
from .engine import check_deadline, columns, describe, metadata
from .fit import DECODER
from .metrics import (
    ALGORITHM,
    FIELDS,
    MILE,
    UNITS,
    cut,
    integer,
    num,
    reps,
    summarize,
    work_starts,
)
from .store import coverage, load
from .trends import DAY, periods


def brief(c, q, end, context, deadline):
    part = q.get("part", "day")
    if part not in PARTS:
        raise ValueError()
    low, high = PARTS[part]
    runs = metadata(c, end, end)
    chosen = []
    unplaced = 0
    for m in runs:
        if part != "day":
            if not m.get("start"):
                unplaced += 1
                continue
            if not low <= dt.datetime.fromisoformat(m["start"]).hour < high:
                continue
        chosen.append(m)
    status = coverage(c, end, end)
    out = dict(
        date=str(end),
        part=part,
        source="Garmin FIT",
        coverage=status["coverage"],
        checked=status["source_watermark"],
        stale=status["stale"],
        missing=status["missing"],
        n=len(chosen),
        unplaced=unplaced,
        runs=[],
    )
    for m in chosen[:4]:
        check_deadline(deadline)
        d = load(c, m["id"])
        end_s = d["r"][-1]["t"]
        cols = ["hr", "W", "speed", "gct", "spm", "step"]
        w = summarize(d, 0, end_s, cols)
        item = {k: m.get(k) for k in ("id", "start", "m", "timer", "elapsed", "gain", "loss", "flags")}
        item.update(
            timer_pace_s_mi=num(MILE * m["timer"] / m["m"]) if m.get("timer") and m.get("m") else None,
            session_hr=m.get("hr"),
            session_W=m.get("W"),
            continuous=w.get("continuous", False),
            seconds=end_s,
            laps=len(d.get("laps", [])),
            work_laps_s=dict(
                Counter(
                    round(lap["s"])
                    for lap in d.get("laps", [])
                    if lap.get("s") and lap.get("intensity") in (0, 5)
                ).most_common(6)
            ),
        )
        if w.get("continuous"):
            item["means"] = {k: w.get(k) for k in cols}
            item["missing_samples"] = w.get("missing", {})
            if end_s >= 120:
                mid = end_s // 2
                halves = [summarize(d, a, b, ["hr", "speed", "W"]) for a, b in ((0, mid), (mid, end_s))]
                item["halves"] = [
                    {k: h.get(k) for k in ("grade_pct", "speed", "W", "hr")} for h in halves
                ]
        else:
            item["quality"] = w.get("quality", {})
        out["runs"].append(item)
    if chosen:
        out["units"] = {k: UNITS[k] for k in cols + ["grade_pct", "m"]}
        out["note"] = (
            "Latest four starts. Session totals and timer pace use FIT summary. Means require complete elapsed seconds. Halves are descriptive."
        )
    elif context:
        out["dashboard"] = context("brief", q, end)
        out["note"] = "No matching FIT. Dashboard cache shown separately. No entry does not prove rest."
    else:
        out["note"] = "No matching FIT. No entry does not prove rest."
    return out


def peak(c, q, end, deadline):
    """A performance profile. Never infer a race prognosis from workout bests."""
    n = integer(q.get("days", 28), 1, 366)
    start = end - (n - 1) * DAY
    target = q.get("target_s", 300)
    surface = q.get("surface", "outdoor")
    if (
        type(target) not in (int, float)
        or not 120 <= target <= 3600
        or surface not in ("any", "outdoor", "indoor")
    ):
        raise ValueError()
    keys = {f"{d}m_s": f"distance:{float(d)}" for d in (400, 800, 1200, 1600, 5000)}
    keys.update(mile_s=f"distance:{MILE}", best_300s_m="m:300", best_300s_W="W:300")
    profile = {k: {} for k in keys}
    counts = Counter()
    dates = []
    sql = """SELECT runs.id,json_extract(meta,'$.date'),json_extract(meta,'$.flags'),cache.result
           FROM runs LEFT JOIN cache ON cache.key=?||runs.hash
           WHERE json_extract(meta,'$.date')<=? ORDER BY json_extract(meta,'$.date') DESC,id DESC LIMIT 10001"""
    for i, (rid, date, flags, raw) in enumerate(c.execute(sql, (f"{DECODER}:{ALGORITHM}:", str(end)))):
        if i >= 10000:
            return {"error": "limit 10000 indexed runs"}
        check_deadline(deadline)
        if not raw:
            counts["pending_index"] += 1
            continue
        data = json.loads(raw)
        if surface != "any" and bool(data["indoor"]) != (surface == "indoor"):
            counts["other_surface"] += 1
            continue
        dates.append(date)
        period = "recent" if date >= str(start) else "prior"
        counts[period] += 1
        for key, cache_key in keys.items():
            found = data.get(cache_key)
            if not found:
                continue
            score, t = found
            field = profile[key]
            field[period + "_n"] = field.get(period + "_n", 0) + 1
            if period not in field or score > field[period]["score"]:
                field[period] = dict(
                    score=score,
                    value=num(abs(score)),
                    date=date,
                    id=rid,
                    t=t,
                    flags=json.loads(flags or "[]"),
                )
    for field in profile.values():
        for p in ("prior", "recent"):
            field.setdefault(p + "_n", 0)
            if p in field:
                del field[p]["score"]
        if "recent" in field and "prior" in field:
            field["recent_minus_prior"] = num(field["recent"]["value"] - field["prior"]["value"])
    observed = profile["mile_s"].get("recent", {}).get("value")
    status = coverage(c, start, end)
    return dict(
        recent_range=[str(start), str(end)],
        recent_coverage=status["coverage"],
        stale=status["stale"],
        checked=status["source_watermark"],
        missing=status["missing"],
        earliest_indexed=min(dates, default=None),
        prior_coverage="unverified",
        surface=surface,
        counts=dict(counts),
        best=profile,
        target=dict(
            mile_s=target,
            split_400_s=num(target * 400 / MILE),
            final_9_344m_s=num(target * (MILE - 1600) / MILE),
            recent_minus_target_s=num(observed - target) if observed is not None else None,
        ),
        method="Per-metric bests in recent window vs all earlier indexed runs. n counts usable runs. FIT rolling distances with interpolated finishes, 300 s best distance and power. t = elapsed start.",
        caution="Different days, grades, effort and instruments. GPS, treadmill or training splits cannot certify a timed mile, readiness or a physiological peak.",
    )


def _hill_samples(c, runs, info, duration, minimum, cols, deadline):
    counts = Counter()
    efforts = []
    for meta in runs:
        check_deadline(deadline)
        d = load(c, meta["id"])
        if d.get("indoor"):
            counts["indoor_runs"] += 1
            continue
        starts = work_starts(d, duration)
        if not starts:
            counts["no_work_laps_runs"] += 1
            continue
        counts["laps"] += len(starts)
        if len(starts) > 48 or any(b - a < duration for a, b in zip(starts, starts[1:])):
            counts["ambiguous_laps"] += len(starts)
            continue
        valid = [t for t in starts if 3 <= t <= d["r"][-1]["t"] - duration]
        counts["incomplete"] += len(starts) - len(valid)
        device = d.get("device", {})
        obs = {
            **_annotations(c, meta["id"]),
            "device": device.get("serial") or d.get("source_device"),
            "firmware": device.get("firmware"),
        }
        for i in range(0, len(valid), 8):
            check_deadline(deadline)
            for row in reps(d, dict(duration=duration, starts=valid[i : i + 8], sensitivity=True), cols):
                if (
                    not row.get("continuous")
                    or row.get("entry_mps") is None
                    or row.get("grade_pct") is None
                ):
                    counts["incomplete"] += 1
                    continue
                if row["grade_pct"] < minimum:
                    counts["below_grade"] += 1
                    continue
                t = row["t"]
                points = _profile(cut(d, t, t + duration))
                if not points or _separation(points[0][0], points[-1][0]) < 20:
                    counts["insufficient_positions"] += 1
                    continue
                row["recovery30_bpm"] = row["hr_change_30_60_90"][0]
                shifts = [n for n in row["shift_m_minus2_to_plus2"] if n is not None]
                row["shift_range_m"] = num(max(shifts) - min(shifts)) if len(shifts) == 5 else None
                efforts.append((meta, row, points, obs))
                if len(efforts) > 500:
                    raise ValueError("too many efforts")
    info.update(eligible=len(efforts), counts=dict(counts))
    return efforts


def hill_history(c, q, end, deadline):
    duration = integer(q.get("duration", 20), 5, 120)
    minimum = q.get("min_grade_pct", 2)
    if type(minimum) not in (int, float) or not 0 <= minimum <= 40:
        raise ValueError()
    cols = columns(q, FIELDS, ("W", "spm", "gct", "balance"))
    limit = integer(q.get("limit", 3), 1, 8)
    cohorts = periods(c, q, end, months_default=6)
    old, new = [
        _hill_samples(c, runs, info, duration, minimum, cols, deadline) for runs, info in cohorts
    ]
    matches = []
    available = set(range(len(old)))
    different = Counter()
    unknown = set()
    for current in new:
        check_deadline(deadline)
        _, row, route, obs = current
        choices = []
        for i in available:
            _, past, track, _ = old[i]
            gradient = abs(past["grade_pct"] - row["grade_pct"])
            entry = abs(past["entry_mps"] - row["entry_mps"])
            if gradient <= 1.5 and entry <= 0.5 and _same_route(route, track):
                distance = sum(_separation(a[0], b[0]) for a, b in zip(route, track)) / len(track)
                choices.append((distance / 12 + gradient / 1.5 + entry / 0.5, i))
        if not choices:
            continue
        _, idx = min(choices)
        available.remove(idx)
        a, b = _confounders(old[idx][3], obs)
        different.update(b)
        unknown.update(a)
        matches.append((old[idx], current))
    metrics = {}
    extra = dict(
        fast5_m="m",
        first5_m="m",
        last5_m="m",
        fade_m="m",
        entry_mps="m/s",
        shift_range_m="m",
        recovery30_bpm="bpm from end",
    )
    for k in ["m", "dz", "grade_pct", *extra, *cols]:
        values = [(a[1][k], b[1][k]) for a, b in matches if None not in (a[1].get(k), b[1].get(k))]
        if k == "recovery30_bpm":
            values = [
                (a[1][k], b[1][k])
                for a, b in matches
                if None not in (a[1].get(k), b[1].get(k))
                and a[1]["recovery_type"] == b[1]["recovery_type"] != "unknown"
            ]
        metrics[k] = {"unit": extra.get(k, UNITS.get(k)), "n": len(values)}
        if values:
            metrics[k].update(
                earlier=num(statistics.median(x for x, y in values)),
                recent=num(statistics.median(y for x, y in values)),
                delta=describe([y - x for x, y in values], ["median", "p25", "p75"]),
            )

    def example(effort):
        m, w, _, _ = effort
        return dict(id=m["id"], date=m["date"], t=w["t"], m=w["m"], grade_pct=w["grade_pct"])

    return dict(
        periods=[info for _, info in cohorts],
        duration=duration,
        min_grade_pct=minimum,
        pairs=len(matches),
        unpaired=[len(old) - len(matches), len(new) - len(matches)],
        metrics=metrics if matches else {},
        examples=[[example(a), example(b)] for a, b in matches[:limit]],
        unknown=sorted(unknown),
        different=dict(different),
        method="Duration-matched FIT work laps. Most recent first, one-to-one nearest eligible earlier lap. Five ordered points within 12 m, relative elevations within 3 m, entry within 0.5 m/s, grade within 1.5 points.",
        caution="Delta = recent minus earlier. Reps can share a session. Check lap timing, terrain and GPS. Recovery requires equivalent labeled rests. Short efforts do not measure economy.",
    )
