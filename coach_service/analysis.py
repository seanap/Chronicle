"""Higher-level calculations use named, bounded inputs. Private annotations are local."""

import datetime as dt
import json
import math
import statistics

from .fit import DECODER
from .metrics import (
    ALGORITHM,
    MILE,
    _edge,
    _stopped,
    best,
    cut,
    fastest_distance,
    integer,
    num,
    reps,
    summarize,
)
from .store import coverage, load


def history(c, q, end, deadline):
    from .engine import check_deadline, metadata

    days = integer(q.get("days", 365), 0, 36500)
    if "distance_m" in q:
        distance = q["distance_m"]
        if (
            type(distance) not in (float, int)
            or not 50 <= distance <= 100000
            or "seconds" in q
            or "by" in q
        ):
            raise ValueError()
    else:
        distance = None
    seconds = integer(q.get("seconds", 20), 1, 86400)
    key = q.get("by", "W")
    if key not in ("W", "m"):
        raise ValueError()
    first = end - dt.timedelta(days=days - 1) if days else dt.date.min
    runs = metadata(c, first, end, 10001)
    if len(runs) > 10000:
        return {"error": "narrow history to 10000 runs"}
    if not days:
        first = dt.date.fromisoformat(runs[-1]["date"]) if runs else end
    result = None
    count = 0
    score_key = f"distance:{float(distance)}" if distance else f"{key}:{seconds}"
    saved = {
        run_id: json.loads(body).get(score_key, "missing")
        for run_id, body in c.execute(
            """SELECT runs.id,cache.result FROM runs JOIN cache ON cache.key=?||runs.hash
           WHERE json_extract(meta,'$.date') BETWEEN ? AND ?""",
            (f"{DECODER}:{ALGORITHM}:", str(first), str(end)),
        )
    }
    for m in runs:
        check_deadline(deadline)
        score = saved.get(m["id"], "missing")
        if score is None:
            continue
        if score == "missing":
            data = load(c, m["id"])
            last = data["r"][-1]["t"]
        if score != "missing":
            value, start = score
        elif distance:
            rows, win = fastest_distance(data, 0, last, distance)
            if not win:
                continue
            value = -win[0]
            start = rows[win[1]]["t"]
        else:
            window = best(data, 0, last, seconds, key, [key] if key == "W" else [])
            if window.get(key) is None:
                continue
            value = window[key]
            start = window["t"]
        count += 1
        if result is None or value > result[0]:
            result = (
                value,
                dict(
                    id=m["id"],
                    date=m["date"],
                    t=start,
                    subsport=m.get("subsport"),
                    **(
                        dict(distance_m=distance, seconds=num(-value), finish="interpolated")
                        if distance
                        else {"seconds": seconds, key: value}
                    ),
                ),
            )
    status = coverage(c, first, end)
    if not days:
        status["coverage"] = "partial" if runs else "unknown"
    return {
        **status,
        "runs": len(runs),
        "usable": count,
        "excluded": len(runs) - count,
        "best": result[1] if result else None,
        "mode": "rolling within indexed runs",
    }


def load_summary(c, q, end, context, deadline):
    from .engine import check_deadline, metadata, week

    threshold = q.get("fast_mps", 5)
    if type(threshold) not in (float, int) or not 0 < threshold <= 12:
        raise ValueError()
    rows = []
    for meta in metadata(c, end - dt.timedelta(days=41), end, 401):
        check_deadline(deadline)
        data = load(c, meta["id"])
        stops = _stopped(data)
        fast = down = usable = graded = 0
        for x, y in zip(data["r"], data["r"][1:]):
            if not _edge(x, y, stops):
                continue
            usable += 1
            fast += int(y["m"] - x["m"] >= threshold)
        if not data.get("indoor"):
            for t in range(0, data["r"][-1]["t"] - 9, 10):
                grade = summarize(data, t, t + 10, [], stops=stops).get("grade_pct")
                if grade is not None:
                    graded += 10
                    if grade <= -1:
                        down += 10
        rows.append((meta, fast, down, usable, graded))
    if len(rows) > 400:
        return {"error": "limit 400 runs in 42 days"}
    out = []
    for days in (7, 28, 42):
        w = week(c, {"days": days}, end)
        inside = [r for r in rows if r[0]["date"] >= w["range"][0]]
        distances = [r[0]["m"] for r in inside if r[0].get("m") is not None]
        valid_s = sum(r[3] for r in inside)
        graded_s = sum(r[4] for r in inside)
        item = dict(
            days=days,
            coverage=w["coverage"],
            runs=w["n"],
            totals=w["indexed_totals"],
            longest_m=max(distances, default=None),
            usable_s=valid_s,
            graded_s=graded_s,
            fast_s=sum(r[1] for r in inside) if valid_s else None,
            downhill_min=num(sum(r[2] for r in inside) / 60) if graded_s else None,
            streak_days=None,
        )
        if w["coverage"] == "complete":
            active = {r[0]["date"] for r in inside if (r[0].get("m") or 0) > 0}
            item["streak_days"] = next(
                (i for i in range(days) if str(end - dt.timedelta(days=i)) not in active), days
            )
        if context:
            dashboard = context("dashboard", {"days": days, "limit": 0}, end)
            for sport in ("strength", "elliptical"):
                seconds = dashboard.get("sports", {}).get(sport, {}).get("time_s")
                item[sport + "_min"] = num(seconds / 60) if seconds is not None else None
            item["other_sports_coverage"] = dashboard.get("coverage")
            item["plan"] = context("plan_totals", {"days": days}, end)
        out.append(item)
    return dict(
        fast_mps=threshold,
        downhill="10 s blocks at or below -1% net grade",
        streak="consecutive days with positive run distance through date, capped at interval",
        other_sports="Chronicle dashboard moving time only",
        plan="Chronicle daily entries, paired delta = actual minus planned miles on days with both",
        periods=out,
    )


def _annotations(c, run_id):
    row = c.execute("SELECT details FROM annotations WHERE id=?", (run_id,)).fetchone()
    return json.loads(row[0]) if row else {}


def _fitness(d, q, a, b, cols, notes):
    start = a + integer(q.get("warmup_s", 600), 0, 7200)
    lag = integer(q.get("lag_s", 0), 0, 90)
    mid = (start + b - lag) // 2
    if mid - start < 60:
        return {"error": "requires two 60 s halves after warmup and HR lag"}
    metrics = list(dict.fromkeys(cols + ["speed", "W", "hr"]))
    windows = []
    for left, right in ((start, mid), (mid, b - lag)):
        base = summarize(d, left, right, metrics)
        delayed = summarize(d, left + lag, right + lag, ["hr"])
        if (
            not base.get("continuous")
            or not delayed.get("continuous")
            or not delayed["hr"]
            or (lag > right - left and not summarize(d, left, right + lag, []).get("continuous"))
        ):
            return {"error": "interrupted effort or missing HR"}
        if not base.get("speed") or not base.get("W"):
            return {"error": "missing speed or power"}
        base["lagged_hr"] = delayed["hr"]
        base["lagged_W_per_bpm"] = round(base["W"] / delayed["hr"], 4)
        base["mps_per_bpm"] = round(base["speed"] / delayed["hr"], 5)
        windows.append(base)
    x, y = windows
    confounders = [
        k
        for k in ("surface", "shoe", "wind_mps", "dewpoint_c", "temperature_c", "rpe", "sensor")
        if k not in notes
    ]
    if None in (x["grade_pct"], y["grade_pct"]) or abs(x["grade_pct"] - y["grade_pct"]) > 1:
        confounders.append("grade")
    if abs(y["speed"] / x["speed"] - 1) > 0.05:
        confounders.append("speed")
    if abs(y["lagged_hr"] - x["lagged_hr"]) > 5:
        confounders.append("heart_rate")
    return dict(
        halves=windows,
        lag_s=lag,
        unknown_or_unmatched=confounders,
        power_hr_change_pct=num((y["lagged_W_per_bpm"] / x["lagged_W_per_bpm"] - 1) * 100),
        speed_hr_change_pct=num((y["mps_per_bpm"] / x["mps_per_bpm"] - 1) * 100),
        second_minus_first={k: num(y[k] - x[k]) for k in cols if None not in (x[k], y[k])},
        method="descriptive halves, not a fitness or readiness score",
    )


def _separation(a, b):
    lat = math.radians((a[0] + b[0]) / 2)
    return math.hypot(a[0] - b[0], (a[1] - b[1]) * math.cos(lat)) * 111195


def _profile(rows, points=5):
    """Direction-aware route landmarks with locally smoothed relative elevation."""
    if len(rows) < points:
        return None
    result = []
    for i in range(points):
        index = round(i * (len(rows) - 1) / (points - 1))
        point = rows[index].get("position")
        heights = [sample.get("z") for sample in rows[max(0, index - 2) : index + 3]]
        if not point or None in heights:
            return None
        result.append((point, statistics.median(heights)))
    return [(point, z - result[0][1]) for point, z in result]


def _same_route(a, b):
    return bool(
        a
        and b
        and _separation(a[0][0], a[-1][0]) >= 20
        and all(_separation(p, q) <= 12 and abs(z - h) <= 3 for (p, z), (q, h) in zip(a, b))
    )


def _confounders(a, b):
    unknown = []
    different = []
    for key, tolerance in (
        ("shoe", None),
        ("surface", None),
        ("sensor", None),
        ("firmware", None),
        ("device", None),
        ("wind_mps", 2),
        ("temperature_c", 3),
        ("dewpoint_c", 3),
        ("rpe", 1),
    ):
        if a.get(key) is None or b.get(key) is None:
            unknown.append(key)
        elif a[key] != b[key] if tolerance is None else abs(a[key] - b[key]) > tolerance:
            different.append(key)
    return unknown, different


def matched(c, q, deadline):
    """Pair equal elapsed blocks only after matching local position, grade, speed and HR."""
    from .engine import check_deadline, columns, describe
    from .metrics import FIELDS, UNITS

    segments = q.get("segments")
    if not isinstance(segments, list) or len(segments) != 2 or segments[0] == segments[1]:
        raise ValueError()
    cols = columns(
        q, FIELDS + ["W_per_bpm"], ("W_per_bpm", "speed", "hr", "spm", "gct", "balance", "step", "vr")
    )
    if not cols or len(cols) > 10:
        raise ValueError()
    lag = integer(q.get("lag_s", 0), 0, 90)
    inputs = []
    details = []
    observations = []
    for seg in segments:
        check_deadline(deadline)
        if not isinstance(seg, dict) or set(seg) != {"id", "a", "b"} or not isinstance(seg["id"], str):
            raise ValueError()
        row = c.execute("SELECT meta FROM runs WHERE id=?", (seg["id"],)).fetchone()
        if not row:
            return {"error": "run not indexed"}
        meta = json.loads(row[0])
        data = load(c, seg["id"])
        last = data["r"][-1]["t"]
        a = integer(seg["a"], 0, last)
        b = integer(seg["b"], a + 60, min(a + 7200, last - lag))
        if data.get("indoor"):
            return {"error": "matched requires outdoor positions"}
        details.append({**seg, "date": meta["date"], "flags": meta.get("flags", [])})
        device = data.get("device", {})
        observations.append(
            {
                **_annotations(c, seg["id"]),
                "device": device.get("serial") or data.get("source_device"),
                "firmware": device.get("firmware"),
            }
        )
        inputs.append((data, a, b, _stopped(data)))
    if abs((inputs[0][2] - inputs[0][1]) - (inputs[1][2] - inputs[1][1])) > 5:
        return {"error": "choose equal-duration sections within 5 s"}
    if segments[0]["id"] == segments[1]["id"] and max(x[1] for x in inputs) < min(x[2] for x in inputs):
        raise ValueError()
    unknown, different = _confounders(*observations)
    reasons = {}
    values = {key: [] for key in cols}
    paired = 0
    n = min((b - a) // 30 for _, a, b, _ in inputs)
    raw = sorted((set(cols) | {"speed", "W", "hr"}) - {"W_per_bpm"})
    for i in range(n):
        check_deadline(deadline)
        blocks = []
        profiles = []
        for data, a, _, stops in inputs:
            t = a + 30 * i
            w = summarize(data, t, t + 30, raw, stops=stops)
            delayed = summarize(data, t + lag, t + lag + 30, ["hr"], stops=stops)
            if (
                not w.get("continuous")
                or not delayed.get("continuous")
                or not delayed["hr"]
                or (lag > 30 and not summarize(data, t, t + lag + 30, [], stops=stops).get("continuous"))
            ):
                break
            if not w["speed"] or w["grade_pct"] is None or not w["m"]:
                break
            w["hr"] = delayed["hr"]
            w["W_per_bpm"] = w["W"] / w["hr"] if w["W"] is not None else None
            blocks.append(w)
            profiles.append(_profile(cut(data, t, t + 30)))
        if len(blocks) != 2:
            reason = "missing_or_interrupted"
        elif not _same_route(*profiles):
            reason = "route_or_profile"
        elif abs(blocks[0]["grade_pct"] - blocks[1]["grade_pct"]) > 1:
            reason = "grade"
        elif abs(blocks[1]["speed"] / blocks[0]["speed"] - 1) > 0.05:
            reason = "speed"
        elif abs(blocks[1]["hr"] - blocks[0]["hr"]) > 5:
            reason = "heart_rate"
        else:
            paired += 1
            for key in values:
                x, y = (w.get(key) for w in blocks)
                if x is not None and y is not None:
                    values[key].append((x, y))
            continue
        reasons[reason] = reasons.get(reason, 0) + 1
    metrics = {}
    for k, v in values.items():
        metrics[k] = dict(unit=UNITS[k], n=len(v))
        if v:
            metrics[k].update(
                first=round(statistics.median(x for x, y in v), 3),
                second=round(statistics.median(y for x, y in v), 3),
                delta=describe([y - x for x, y in v], ["median", "p25", "p75"]),
            )
    return dict(
        segments=details,
        block_s=30,
        lag_s=lag,
        blocks=n,
        paired=paired,
        excluded=reasons,
        unknown=unknown,
        different=different,
        metrics=metrics,
        method="Median of paired FIT blocks. Delta = second minus first. Ordered GPS 12 m, smoothed profile 3 m, grade 1 point, speed 5%, HR 5 bpm.",
        caution="Descriptive comparison only. Check conditions and equipment before interpretation.",
    )


def _hills(d, q, cols):
    if d.get("indoor"):
        return {"error": "outdoor positions required"}
    rows = reps(
        d, {**q, "sensitivity": True}, list(dict.fromkeys(cols + ["W", "spm", "gct", "balance"]))
    )
    groups = []
    for index, row in enumerate(rows, 1):
        if not row.get("continuous") or row.get("grade_pct") is None:
            row["match"] = "insufficient recording"
            continue
        segment = cut(d, row["t"], row["t"] + row["s"])
        points = _profile(segment)
        if not points or _separation(points[0][0], points[-1][0]) < 20:
            row["match"] = "insufficient positions"
            continue
        for group in groups:
            if all(
                abs(rows[i - 1]["grade_pct"] - row["grade_pct"]) <= 1.5
                and _same_route(points, reference)
                for i, reference in group
            ):
                group.append((index, points))
                break
        else:
            groups.append([(index, points)])
    terrain = [[i for i, _ in group] for group in groups if len(group) > 1]
    starts = []
    for group in terrain:
        values = [rows[i - 1].get("entry_mps") for i in group]
        spread = None if None in values else num(max(values) - min(values))
        starts.append(
            dict(reps=group, entry_spread_mps=spread, comparable=spread is not None and spread <= 0.5)
        )
    return dict(
        reps=rows,
        matched_groups=terrain,
        entry_checks=starts,
        unpaired=[i for i in range(1, len(rows) + 1) if not any(i in g for g in terrain)],
        method="Terrain groups require five ordered positions within 12 m, relative median altitude within 3 m and net grade within 1.5 points. Comparable entries require spread at most 0.5 m/s.",
        uncertainty="GPS and speed lag. Only compare performance with comparable entries. Verify lap boundaries.",
    )


def _track(d, notes):
    track = notes.get("track")
    if not track:
        return {"error": "requires local measured track marks and lane"}
    marks = track["marks_s"]
    if not summarize(d, round(marks[0]), round(marks[-1]), []).get("continuous"):
        return {"error": "recording interrupted"}
    splits = [
        dict(end_m=m, elapsed_s=num(t - marks[0]))
        for m, t in zip([100, 200, 400, 800, 1200, 1600, MILE], marks[1:])
    ]
    times = [marks[i] for i in (0, 3, 4, 5, 6)]
    quarters = [b - a for a, b in zip(times, times[1:])]
    parts = [
        summarize(d, round(a), round(b), ["W", "spm", "step", "gct", "speed"])
        for a, b in zip(times, times[1:])
    ]
    return dict(
        kind="local measured marks",
        lane=track["lane"],
        splits=splits,
        mile_s=num(marks[-1] - marks[0]),
        quarters=parts,
        quarter_sd_s=num(statistics.pstdev(quarters)),
        fade_400_s=num(quarters[-1] - quarters[0]),
        planned_rest_s=track.get("planned_rest_s"),
        actual_rest_s=track.get("actual_rest_s"),
    )


def _treadmill(d, notes, q):
    lag = integer(q.get("lag_s", 0), 0, 90)
    if not d.get("indoor"):
        return {"error": "indoor run required"}
    blocks = notes.get("belt")
    if not blocks:
        return {"error": "requires local belt speed and incline log"}
    segments = []
    for a, b, speed, grade in blocks:
        w = summarize(d, a, b, ["hr", "W"])
        # Drop the transition rather than sampling HR from the next belt stage.
        steady = summarize(d, a + lag, b, ["hr", "W"]) if lag and b > a + lag else w if not lag else {}
        segments.append(
            dict(
                a=a,
                b=b,
                belt_mps=speed,
                incline_pct=grade,
                belt_m=num((b - a) * speed),
                watch_m=w.get("m"),
                hr=w.get("hr"),
                W=w.get("W"),
                continuous=w.get("continuous"),
                settled_hr=steady.get("hr"),
                settled_W_per_bpm=steady.get("W_per_bpm"),
                settled_seconds=max(0, b - a - lag),
            )
        )
    return dict(
        source="local belt log",
        lag_s=lag,
        segments=segments,
        rpe=notes.get("rpe"),
        calibrated_m=notes.get("calibrated_m"),
    )


def analyze(c, q, meta, data, a, b, cols):
    op = q["op"]
    notes = _annotations(c, meta["id"])
    if op == "fitness":
        return _fitness(data, q, a, b, cols, notes)
    if op == "hills":
        return _hills(data, q, cols)
    if op == "track":
        return _track(data, notes)
    if op == "treadmill":
        return _treadmill(data, notes, q)
    if op == "gap":
        value = data.get("garmin_gap_speed")
        if not value or data.get("indoor"):
            return {"error": "no recorded outdoor Garmin grade-adjusted speed"}
        return dict(
            source="Garmin activity average",
            model="Garmin proprietary",
            speed_mps=value,
            pace_s_mi=num(MILE / value),
            uncertainty="algorithm and peak duration unavailable",
            distance_m=meta.get("m"),
            elapsed_s=meta.get("elapsed"),
        )
    raise ValueError()
