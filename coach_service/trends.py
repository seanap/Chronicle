"""Bounded block statistics and speed/grade matching across local-date cohorts."""

import bisect
import calendar
import datetime as dt
import math
import statistics
from collections import Counter, defaultdict

from .engine import STATS, check_deadline, columns, day, describe, metadata
from .metrics import DERIVED, FIELDS, UNITS, _stopped, cut, integer, summarize
from .store import coverage, load

METRICS = FIELDS + DERIVED
DAY = dt.timedelta(days=1)


def _numeric(x):
    return type(x) in (float, int) and math.isfinite(x)


def _filters(q):
    filters = q.get("filters", {})
    if not isinstance(filters, dict):
        raise ValueError()
    for k, bounds in filters.items():
        if (
            k not in METRICS
            or not isinstance(bounds, list)
            or len(bounds) != 2
            or not all(_numeric(x) for x in bounds)
            or bounds[0] > bounds[1]
        ):
            raise ValueError()
    return filters


def _stats(q):
    names = q.get("stats", ["median", "p25", "p75"])
    if (
        not isinstance(names, list)
        or not names
        or len(set(names)) != len(names)
        or any(k not in STATS for k in names)
    ):
        raise ValueError()
    return names


def _grouping(q):
    by = q.get("group_by")
    if by in METRICS:
        edges = q["bins"]
        if (
            not isinstance(edges, list)
            or not 2 <= len(edges) <= 13
            or not all(_numeric(n) for n in edges)
            or any(a >= b for a, b in zip(edges, edges[1:]))
        ):
            raise ValueError()
        return by, edges
    if "bins" in q or ("group_by" in q and by not in ("run", "week", "month", "year", "day")):
        raise ValueError()
    if by is None and ("limit" in q or "offset" in q):
        raise ValueError()
    return by, None


def _group_key(by, edges, meta, w):
    if edges:
        v = w.get(by)
        if v is None or not edges[0] <= v <= edges[-1]:
            return None
        return min(len(edges) - 2, bisect.bisect_right(edges, v) - 1)
    if by == "run":
        return meta["id"]
    date = day(meta["date"])
    if by == "week":
        return str(date - DAY * date.weekday())
    return str(date)[: {"month": 7, "year": 4, "day": 10}[by]]


def _blocks(c, runs, q, needed, deadline, counts, *, steady=False):
    """Yield only complete disjoint elapsed blocks. A positive lag shifts HR forward."""
    block = integer(q.get("block_s", 60 if steady else 30), 30 if steady else 5, 600)
    lag = integer(q.get("lag_s", 0), 0, 90)
    skip = integer(q.get("exclude_m", 0), 0, 100000)
    warm = integer(q.get("warmup_s", 300 if steady else 0), 0, 7200)
    filters = _filters(q)
    surface = q.get("surface", "outdoor" if steady else "any")
    if surface not in ("outdoor", "indoor", "any"):
        raise ValueError()
    needed = set(needed) | set(filters)
    if steady:
        needed.add("speed")
    if "W_per_bpm" in needed:
        needed.update(("hr", "W"))
    if "m_per_beat" in needed:
        needed.add("hr")
    raw = sorted(needed.intersection(FIELDS))
    for meta in runs:
        check_deadline(deadline)
        d = load(c, meta["id"])
        if surface != "any" and bool(d.get("indoor")) != (surface == "indoor"):
            counts["wrong_surface_runs"] += 1
            continue
        begin = next(
            (r["t"] for r in d["r"] if r["t"] >= warm and r.get("m") is not None and r["m"] >= skip),
            None,
        )
        if begin is None or begin + block > d["r"][-1]["t"]:
            counts["too_short_runs"] += 1
            continue
        stops = _stopped(d)
        for t in range(begin, d["r"][-1]["t"] - block + 1, block):
            counts["blocks"] += 1
            if counts["blocks"] % 128 == 0:
                check_deadline(deadline)
            w = summarize(d, t, t + block, raw, stops=stops)
            if not w.get("continuous"):
                counts["interrupted"] += 1
                continue
            if lag and "hr" in raw:
                # Check the entire span, including any gap between effort and delayed HR.
                if not summarize(d, t, t + block + lag, [], stops=stops).get("continuous"):
                    counts["interrupted"] += 1
                    continue
                hr = summarize(d, t + lag, t + block + lag, ["hr"], stops=stops).get("hr")
                w["hr"] = hr
                w["W_per_bpm"] = round(w["W"] / hr, 3) if hr and w.get("W") is not None else None
                w["m_per_beat"] = round(60 * w["m"] / block / hr, 4) if hr else None
            if any(w.get(k) is None or not lo <= w[k] <= hi for k, (lo, hi) in filters.items()):
                counts["filtered"] += 1
                continue
            if steady:
                if not w.get("speed") or not w.get("m") or w.get("grade_pct") is None:
                    counts["missing_speed_or_grade"] += 1
                    continue
                speed = w["speed"]
                # Require a stable positive speed and agreement with recorded distance.
                if (
                    speed < 1
                    or abs(w["m"] / block - speed) > 0.1 * speed
                    or any(abs(row["speed"] - speed) > 0.1 * speed for row in cut(d, t + 1, t + block))
                ):
                    counts["variable_speed"] += 1
                    continue
            yield meta, w


def _relationship(pairs, pair):
    out = dict(x=pair[0], y=pair[1], n=len(pairs))
    if len(pairs) < 3:
        return {**out, "reason": "fewer than three complete pairs"}
    x, y = zip(*pairs)
    if min(x) == max(x) or min(y) == max(y):
        return {**out, "reason": "constant input"}
    result = statistics.linear_regression(x, y)
    return {
        **out,
        "pearson_r": round(statistics.correlation(x, y), 4),
        "slope": round(result.slope, 5),
        "intercept": round(result.intercept, 4),
        "method": "descriptive y on x, repeated efforts may be dependent",
    }


def aggregate(c, q, runs, deadline):
    if len(runs) > 400:
        return {"error": "limit 400 runs per interval"}
    cols = columns(q, METRICS, ("W", "hr", "gct"))
    stats = _stats(q)
    pair = q.get("pair", [])
    weight = q.get("weight", "block")
    if not cols or weight not in ("block", "run"):
        raise ValueError()
    if "pair" in q and (
        not isinstance(pair, list)
        or len(pair) != 2
        or pair[0] == pair[1]
        or not all(k in METRICS for k in pair)
    ):
        raise ValueError()
    by, edges = _grouping(q)
    offset = integer(q.get("offset", 0), 0, 9999)
    limit = integer(q.get("limit", 5), 1, 12)
    needed = set(cols) | set(pair)
    if edges:
        needed.add(by)
    counts = Counter()
    matched = 0
    used = set()
    groups = defaultdict(lambda: defaultdict(list))
    if not by:
        groups[0]
    for meta, w in _blocks(c, runs, q, needed, deadline, counts):
        key = _group_key(by, edges, meta, w) if by else 0
        if key is None:
            counts["unbinned"] += 1
            continue
        if matched >= 100000:
            return {"error": "narrow query"}
        groups[key][meta["id"]].append(tuple(w.get(k) for k in cols + pair))
        matched += 1
        used.add(meta["id"])

    def summarize_group(items):
        values = {k: [] for k in cols}
        pairs = []
        count = sum(len(rows) for rows in items.values())
        for rows in items.values():
            for i, k in enumerate(cols):
                v = [r[i] for r in rows if r[i] is not None]
                if v:
                    values[k].extend([statistics.median(v)] if weight == "run" else v)
            if pair:
                xy = [r[-2:] for r in rows if None not in r[-2:]]
                if xy:
                    pairs.extend(
                        [tuple(statistics.median(axis) for axis in zip(*xy))] if weight == "run" else xy
                    )
        expected = len(items) if weight == "run" else count
        metrics = {
            k: dict(
                **describe(v, stats),
                expected=expected,
                fraction=round(len(v) / expected, 3) if expected else None,
                unit=UNITS[k],
                source="calculated" if k in DERIVED else "FIT",
            )
            for k, v in values.items()
        }
        result = {"metrics": metrics}
        if pair:
            result["relationship"] = _relationship(pairs, pair)
        return result

    out = dict(
        runs=len(runs),
        matched_runs=len(used),
        blocks=counts["blocks"],
        matched=matched,
        excluded=counts["blocks"] - matched,
        interrupted=counts["interrupted"],
        block_s=q.get("block_s", 30),
        lag_s=q.get("lag_s", 0),
        counts=dict(counts),
        weight="equal complete blocks"
        if weight == "block"
        else "equal run medians per metric within group",
    )
    if not by:
        return {**out, **summarize_group(groups[0])}
    keys = sorted(groups, reverse=not edges)
    out.update(group_by=by, offset=offset, total_groups=len(keys), groups=[])
    if edges:
        out.update(unit=UNITS[by], bins="lower inclusive, upper exclusive except final upper bound")
    for k in keys[offset : offset + limit]:
        check_deadline(deadline)
        items = groups[k]
        label = edges[k : k + 2] if edges else k
        out["groups"].append(
            dict(
                key=label,
                runs=len(items),
                blocks=sum(map(len, items.values())),
                **summarize_group(items),
            )
        )
    return out


def periods(c, q, end, months_default=0):
    n = integer(q.get("days", 28), 1, 180)
    start = end - (n - 1) * DAY
    if "baseline" in q:
        if "months_ago" in q:
            raise ValueError()
        previous = day(q["baseline"])
    elif "months_ago" in q or months_default:
        months = integer(q.get("months_ago", months_default), 1, 240)
        y, m = divmod(end.year * 12 + end.month - 1 - months, 12)
        previous = dt.date(y, m + 1, min(end.day, calendar.monthrange(y, m + 1)[1]))
    else:
        previous = start - DAY
    if previous >= start:
        raise ValueError("overlapping cohorts")
    result = []
    for last in (previous, end):
        first = last - (n - 1) * DAY
        runs = metadata(c, first, last, 401)
        if len(runs) > 400:
            raise ValueError()
        status = coverage(c, first, last)
        result.append(
            (
                runs,
                dict(
                    runs=len(runs),
                    **{
                        k: status[k]
                        for k in (
                            "range",
                            "coverage",
                            "stale",
                            "source_watermark",
                            "missing",
                            "failed_imports",
                        )
                    },
                ),
            )
        )
    return result


def progress(c, q, end, deadline):
    """Stratify stable outdoor efforts. Equal session weight within each stratum."""
    cols = columns(q, METRICS, ("hr", "m_per_beat", "W_per_bpm", "spm", "gct"))
    if not 1 <= len(cols) <= 8:
        raise ValueError()
    minimum = integer(q.get("min_runs", 1), 1, 100)
    offset = integer(q.get("offset", 0), 0, 10000)
    limit = integer(q.get("limit", 4), 1, 8)
    cols = list(dict.fromkeys(["speed", "grade_pct"] + cols))
    cohorts = []
    groups = []
    for runs, info in periods(c, q, end):
        counts = Counter()
        bins = defaultdict(lambda: defaultdict(list))
        for meta, w in _blocks(c, runs, q, cols, deadline, counts, steady=True):
            key = (math.floor(w["speed"] * 5 + 0.5), math.floor(w["grade_pct"] + 0.5))
            bins[key][meta["id"]].append(tuple(w.get(k) for k in cols))
            counts["eligible"] += 1
            if counts["eligible"] > 50000:
                return {"error": "narrow query"}
        groups.append(bins)
        cohorts.append(dict(**info, counts=dict(counts)))
    common = [
        k for k in groups[0].keys() & groups[1].keys() if min(len(g[k]) for g in groups) >= minimum
    ]
    common.sort(key=lambda k: (-min(len(g[k]) for g in groups), -sum(len(g[k]) for g in groups), k))
    cells = []
    for key in common[offset : offset + limit]:
        check_deadline(deadline)
        items = [g[key] for g in groups]
        counts = [len(r) for r in items]
        cell = dict(
            center=[key[0] / 5, key[1]],
            runs=counts,
            blocks=[sum(map(len, r.values())) for r in items],
            example_ids=[next(iter(r)) for r in items],
            metrics={},
        )
        for i, col in enumerate(cols):
            samples = []
            for runs in items:
                values = []
                for rows in runs.values():
                    valid = [r[i] for r in rows if r[i] is not None]
                    if valid:
                        values.append(statistics.median(valid))
                samples.append(describe(values, ["median", "p25", "p75"]))
            a, b = samples
            delta = round(b["median"] - a["median"], 3) if min(a["n"], b["n"]) >= minimum else None
            cell["metrics"][col] = [
                a.get("median"),
                b.get("median"),
                delta,
                a["n"],
                b["n"],
                a.get("p25"),
                a.get("p75"),
                b.get("p25"),
                b.get("p75"),
            ]
        cells.append(cell)
    return dict(
        periods=cohorts,
        group_count=len(common),
        offset=offset,
        groups=cells,
        units={k: UNITS[k] for k in cols},
        columns=["earlier", "recent", "delta", "n1", "n2", "p25_1", "p75_1", "p25_2", "p75_2"],
        block_s=q.get("block_s", 60),
        lag_s=q.get("lag_s", 0),
        warmup_s=q.get("warmup_s", 300),
        method="Median and quartiles of outdoor run medians. Centers [speed m/s, grade %], bins 0.2 m/s by 1 point. Speed stable within 10%. Sorted by shared run support.",
        caution="Efficiency proxies only. Small n, terrain, HR lag, temperature, sensors and shoes can confound. Missing channels have separate counts. Use matched for the same route.",
    )
