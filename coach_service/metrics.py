"""Elapsed-time windows. A measurement at t describes the preceding second."""

import bisect
import math
import statistics

FIELDS = "hr W spm gct balance vo vr step speed temp_c".split()
UNITS = dict(
    hr="bpm",
    W="W",
    spm="steps/min",
    gct="ms",
    balance="%",
    vo="mm",
    vr="%",
    step="m",
    speed="m/s",
    temp_c="degC (device)",
    m="m",
    dz="m",
    grade_pct="%",
    pace_s_mi="s/mi",
    W_per_bpm="W/bpm",
    m_per_beat="m/beat",
    t="s",
    s="s",
    z="m",
)
DERIVED = ["grade_pct", "W_per_bpm", "pace_s_mi", "m_per_beat"]
MILE = 1609.344
ALGORITHM = 2


def num(value):
    return round(value, 2) if value is not None else None


def integer(value, low, high):
    if type(value) is not int or not low <= value <= high:
        raise ValueError("integer out of range")
    return value


def cut(d, a, b):
    rows = d["r"]
    i = bisect.bisect_left(rows, a, key=lambda x: x["t"])
    j = bisect.bisect_right(rows, b, key=lambda x: x["t"])
    return rows[i:j]


def _stopped(d):
    stops = set(d["stops"])
    if d.get("events"):
        off = None
        for t, on in sorted(d["events"]):
            if not on and off is None:
                off = t
            if on and off is not None:
                stops.update(range(max(0, off), min(t, d["r"][-1]["t"])))
                off = None
        if off is not None:
            stops.update(range(max(0, off), d["r"][-1]["t"]))
    return stops


def _edge(x, y, stops):
    return (
        x["t"] not in stops
        and y["t"] == x["t"] + 1
        and None not in (x["m"], y["m"])
        and 0 <= y["m"] - x["m"] <= 12
    )


def valid(d, r):
    stops = _stopped(d)
    return len(r) > 1 and all(_edge(x, y, stops) for x, y in zip(r, r[1:]))


def summarize(d, a, b, cols, *, stops=None):
    rows = cut(d, a, b)
    n = b - a
    if not rows or n <= 0:
        return {"from": a, "to": b, "continuous": False, "error": "no complete seconds"}
    stops = _stopped(d) if stops is None else stops
    x, y = rows[0], rows[-1]
    gap = len(rows) != n + 1
    pause = any(t in stops for t in range(a, b)) if stops else False
    ok = not gap and not pause and all(_edge(i, j, stops) for i, j in zip(rows, rows[1:]))
    m = y["m"] - x["m"] if ok else None
    rise = None if not ok or d.get("indoor") or None in (x["z"], y["z"]) else y["z"] - x["z"]
    result = dict(
        t=a,
        s=n,
        m=num(m),
        continuous=ok,
        pace_s_mi=num(MILE * n / m) if m else None,
        dz=num(rise),
        grade_pct=num(100 * rise / m) if m and rise is not None else None,
        quality=dict(expected=n, valid={}, fraction={}, pause=pause, gap=gap),
    )
    for k in cols:
        values = [p[k] for p in rows if p["t"] > a and p.get(k) is not None]
        count = len(values)
        result["quality"]["valid"][k] = count
        result["quality"]["fraction"][k] = round(count / n, 3)
        result[k] = num(statistics.fmean(values)) if ok and count == n else None
        if count != n:
            result.setdefault("missing", {})[k] = n - count
    if result.get("W") is not None and result.get("hr"):
        result["W_per_bpm"] = round(result["W"] / result["hr"], 3)
    if m is not None and result.get("hr"):
        result["m_per_beat"] = round(60 * m / n / result["hr"], 4)
    return result


def best(d, a, b, sec, key, cols):
    rows = cut(d, a, b)
    stops = _stopped(d)
    best_value, at, start = -math.inf, None, 0
    power, missing = 0, 0
    for i, row in enumerate(rows):
        if i and not _edge(rows[i - 1], row, stops):
            start = i
        power += row.get("W") or 0
        missing += int(row.get("W") is None)
        if i < sec:
            continue
        prev = rows[i - sec]
        power -= prev.get("W") or 0
        missing -= int(prev.get("W") is None)
        if i - start < sec or (key == "W" and missing):
            continue
        value = row["m"] - prev["m"] if key == "m" else power / sec
        if value > best_value:
            best_value, at = value, row["t"]
    if at is None:
        return {"s": sec, "error": "no complete window"}
    return summarize(d, at - sec, at, cols, stops=stops)


def fastest_distance(d, a, b, distance):
    rows = cut(d, a, b)
    win, left, stops = None, 0, _stopped(d)
    for i, x in enumerate(rows):
        if not i:
            continue
        y = rows[i - 1]
        if not _edge(y, x, stops):
            left = i
            continue
        while left < i and x["m"] - rows[left]["m"] >= distance:
            target = rows[left]["m"] + distance
            if x["m"] > y["m"]:
                duration = y["t"] + (target - y["m"]) / (x["m"] - y["m"]) - rows[left]["t"]
                if win is None or duration < win[0] - 1e-8:
                    win = duration, left, i
            left += 1
    return rows, win


def personal_bests(d):
    """Cache common duration and distance efforts once per original and algorithm."""
    result = {
        "channels": [k for k in FIELDS + ["m", "z"] if any(x.get(k) is not None for x in d["r"])],
        "indoor": bool(d.get("indoor")),
    }
    end = d["r"][-1]["t"]
    for seconds in (5, 20, 60, 180, 300):
        for key in ("W", "m"):
            window = best(d, 0, end, seconds, key, ["W"] if key == "W" else [])
            result[f"{key}:{seconds}"] = [window[key], window["t"]] if key in window else None
    for distance in (100, 200, 400, 800, 1000, 1200, 1600, MILE, 5000, 10000):
        rows, win = fastest_distance(d, 0, end, distance)
        result[f"distance:{float(distance)}"] = [-win[0], rows[win[1]]["t"]] if win else None
    return result


def mile(d, a, b, cols):
    rows, win = fastest_distance(d, a, b, MILE)
    if not win:
        return {"error": "no uninterrupted recorded mile"}
    duration, left, right = win
    start = rows[left]
    last = start["t"]
    splits, quarters = [], []
    for dist in (100, 200, 400, 800, 1200, 1600, MILE):
        m = start["m"] + dist
        j = bisect.bisect_left(rows, m, left, right + 1, key=lambda v: v["m"])
        p, q = rows[j - 1], rows[j]
        t = p["t"] + (m - p["m"]) / (q["m"] - p["m"])
        split = dict(end_m=dist, elapsed_s=num(t - start["t"]))
        if dist >= 400:
            segment = summarize(d, round(last), round(t), cols)
            split.update(split_s=num(t - last), **{k: segment.get(k) for k in cols})
            split["quality"] = segment.get("quality")
            if dist <= 1600:
                quarters.append(t - last)
            last = t
        splits.append(split)
    rise = (
        None
        if d.get("indoor") or None in (rows[right]["z"], start["z"])
        else rows[right]["z"] - start["z"]
    )
    return dict(
        kind="rolling recorded distance",
        finish="interpolated",
        dynamics="rounded seconds",
        start_s=start["t"],
        mile_s=num(duration),
        splits=splits,
        net_z_m=num(rise),
        last_minus_first_400_s=num(quarters[-1] - quarters[0]),
        quarter_sd_s=num(statistics.pstdev(quarters)),
    )


def work_starts(d, duration):
    return [
        lap["t"]
        for lap in d["laps"]
        if lap.get("s") and abs(lap["s"] - duration) <= 0.6 and lap.get("intensity") not in (1, 2, 3, 4)
    ]


def recovery(d, end, nxt, kind):
    values, peak = [], None
    for delta in (0, 30, 60, 90):
        window = cut(d, end, end + delta)
        good = end + delta < nxt and len(window) == delta + 1 and (delta == 0 or valid(d, window))
        values.append(window[-1].get("hr") if good else None)
    post = cut(d, end, min(end + 30, nxt - 1))
    if post and post[0]["t"] == end:
        usable = []
        stops = _stopped(d)
        for i, row in enumerate(post):
            if row.get("hr") is None or (i and not _edge(post[i - 1], row, stops)):
                break
            usable.append(row)
        if usable:
            top = max(usable, key=lambda row: row["hr"])
            peak = [top["hr"], top["t"] - end]
    out = dict(
        hr_end_30_60_90=values,
        hr_peak_bpm_delay_s=peak,
        hr_change_30_60_90=[v - values[0] if None not in (values[0], v) else None for v in values[1:]],
        recovery_type=kind,
    )
    if None in values:
        out["recovery_flags"] = "missing, gap, stop or next rep"
    return out


def reps(d, q, cols):
    dur = integer(q.get("duration", 20), 5, 1800)
    auto = work_starts(d, dur)
    starts = q.get("starts", auto)
    if not isinstance(starts, list) or not 1 <= len(starts) <= 8:
        raise ValueError("1-8 reps")
    if any(type(t) is not int for t in starts) or any(y - x < dur for x, y in zip(starts, starts[1:])):
        raise ValueError("overlapping reps")
    end = d["r"][-1]["t"]
    out = []
    for idx, t in enumerate(starts):
        e = integer(t, 0, end - dur) + dur
        row = summarize(d, t, e, cols)
        if not row.get("continuous"):
            row["error"] = "interrupted or incomplete rep"
            row["usable_5s"] = [
                s for s in range(t, e - 4, 5) if summarize(d, s, s + 5, [])["continuous"]
            ][:12]
            out.append(row)
            continue
        middle = t + (dur - 5) // 2
        peak = best(d, t, e, 5, "m", [])
        peak_w = best(d, t, e, 5, "W", ["W"])
        first, mid, last = [summarize(d, s, s + 5, [])["m"] for s in (t, middle, e - 5)]
        row.update(
            fast5_m=peak.get("m"),
            fast5_start=peak.get("t"),
            peak5_W=peak_w.get("W"),
            peak5_start=peak_w.get("t"),
            first5_m=first,
            middle5_m=mid,
            last5_m=last,
            fade_m=num(last - first),
            entry_mps=summarize(d, t - 3, t, ["speed"]).get("speed") if t >= 3 else None,
        )
        nxt = min(
            [end + 1]
            + starts[idx + 1 :]
            + [s for s in auto if s >= e]
            + [lap["t"] for lap in d["laps"] if lap.get("intensity") in (0, 5) and lap["t"] >= e]
        )
        kind = next(
            (
                {1: "rest", 4: "recovery"}.get(lap.get("intensity"), "unknown")
                for lap in d["laps"]
                if lap["t"] == e
            ),
            "unknown",
        )
        row.update(recovery(d, e, nxt, kind))
        if q.get("sensitivity"):
            row["shift_m_minus2_to_plus2"] = [
                summarize(d, t + i, e + i, []).get("m") if t + i >= 0 else None
                for i in (-2, -1, 0, 1, 2)
            ]
            row["speed_peak_offset_s"] = None
            speeds = cut(d, t, e + 2)
            if all(p.get("speed") is not None for p in speeds) and valid(d, speeds):
                row["speed_peak_offset_s"] = max(speeds, key=lambda p: p["speed"])["t"] - peak["t"]
        out.append(row)
    return out
