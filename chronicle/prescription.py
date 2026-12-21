"""Strict running prescriptions. All target references are explicit athlete inputs."""

import re

from itertools import count

MILE = 1609.344
KINDS = ("warmup", "cooldown", "run", "recovery", "rest")
TARGETS = {
    "watts": (2, "power.zone", 3000),
    "rpm": (3, "cadence", 350),
    "bpm": (4, "heart.rate.zone", 250),
    "pace": (6, "pace.zone", 3600),
}
ENDS = {
    "lap": (1, "lap.button"),
    "s": (2, "time"),
    "m": (3, "distance"),
    "watts": (5, "power"),
    "bpm": (6, "heart.rate"),
}


class PrescriptionError(ValueError):
    """Only constant, shareable messages."""


def check(ok, reason):
    if not ok:
        raise PrescriptionError(reason)


def target(raw, refs):
    check(isinstance(raw, str) and len(raw) <= 80, "Expected target string")
    if raw == "free":
        return dict(
            targetType=dict(
                workoutTargetTypeId=1, workoutTargetTypeKey="no.target", displayOrder=1
            )
        )
    match = re.fullmatch(r"(pace|watts|rpm|bpm):(.+)", raw)
    check(match, "Use pace:420-435, bpm:z2, watts:250, rpm:175 or free")
    unit, expr = match.groups()
    tid, key, limit = TARGETS[unit]
    out = dict(
        targetType=dict(
            workoutTargetTypeId=tid, workoutTargetTypeKey=key, displayOrder=tid
        )
    )
    if re.fullmatch("z[1-7]", expr):
        check(unit == "watts" or (unit == "bpm" and int(expr[1]) <= 5), "Invalid zone")
        return dict(out, zoneNumber=int(expr[1]))

    def resolve(token):
        if token.isdigit() and token.isascii():
            return int(token)
        m = re.fullmatch(r"\$([a-zA-Z0-9_]{1,24})([+-]\d+|\*\d+%)?", token)
        check(m, "Use numeric limits or $name with optional +seconds or *percent%")
        name, delta = m.groups()
        base = refs.get(unit + ":" + name)
        check(
            type(base) in (int, float) and 0 < base <= limit,
            "Supply athlete reference in refs using unit:name",
        )
        if not delta:
            return base
        return (
            base * int(delta[1:-1]) / 100
            if delta.startswith("*")
            else base + int(delta)
        )

    bounds = expr.split("..") if "$" in expr else expr.split("-")
    check(len(bounds) <= 2, "Expected one target or a range")
    lo, hi = resolve(bounds[0]), resolve(bounds[-1])
    check(0 < lo <= hi <= limit, "Target bounds invalid or reversed")
    if unit == "pace":
        check(lo >= 90, "Pace requires seconds per mile")
        lo, hi = MILE / hi, MILE / lo
    return dict(out, targetValueOne=lo, targetValueTwo=hi)


def compile_run(spec):
    check(
        isinstance(spec, dict)
        and not spec.keys()
        - {"type", "label", "description", "refs", "steps", "miles"},
        "Unexpected run fields",
    )
    refs = spec.get("refs", {})
    check(
        isinstance(refs, dict)
        and all(
            isinstance(k, str)
            and re.fullmatch(r"(pace|watts|bpm|rpm):\w{1,24}", k)
            and type(v) in (int, float)
            and 0 < v <= 3600
            for k, v in refs.items()
        ),
        "Invalid athlete references",
    )
    desc = spec.get("description", "")
    check(
        isinstance(desc, str) and len(desc) <= 512, "Description exceeds 512 characters"
    )
    order = count(1)
    totals = {k: dict(m=0, s=0, unknown_m=False, unknown_s=False) for k in KINDS}
    remaining = []

    def emit(rows, depth=0, mult=1, skip=0):
        check(
            isinstance(rows, list) and 1 <= len(rows) <= 30 and depth <= 2,
            "Use 1-30 steps and at most two repeat levels",
        )
        result = []
        for i, row in enumerate(rows):
            n = next(order)
            check(n <= 50 and isinstance(row, dict), "Use at most 50 native steps")
            if "repeat" in row:
                times = row["repeat"]
                children = row.get("steps")
                between = row.get("between_only", False)
                check(
                    not row.keys() - {"repeat", "steps", "between_only"}
                    and type(times) == int
                    and 2 <= times <= 30
                    and type(between) == bool,
                    "Invalid repeat group",
                )
                if between:
                    check(
                        isinstance(children, list)
                        and len(children) > 1
                        and isinstance(children[-1], dict)
                        and children[-1].get("type") in ("recovery", "rest"),
                        "End between_only group with recovery or rest",
                    )
                result.append(
                    dict(
                        type="RepeatGroupDTO",
                        stepOrder=n,
                        stepType=dict(
                            stepTypeId=6, stepTypeKey="repeat", displayOrder=6
                        ),
                        numberOfIterations=times,
                        skipLastRestStep=between,
                        endCondition=dict(
                            conditionTypeId=7,
                            conditionTypeKey="iterations",
                            displayable=False,
                            displayOrder=7,
                        ),
                        endConditionValue=times,
                        workoutSteps=emit(
                            children, depth + 1, mult * times, mult if between else 0
                        ),
                    )
                )
                continue
            kind = row.get("type")
            d = row.get("duration")
            check(
                kind in KINDS
                and isinstance(d, str)
                and not row.keys() - {"type", "duration", "target", "instructions"},
                "Invalid running step",
            )
            cue = row.get("instructions", "")
            check(
                isinstance(cue, str) and len(cue) <= 128,
                "Use up to 128 characters for step instructions",
            )
            k = KINDS.index(kind) + 1
            step = dict(
                type="ExecutableStepDTO",
                stepOrder=n,
                stepType=dict(
                    stepTypeId=k,
                    stepTypeKey="interval" if k == 3 else kind,
                    displayOrder=k,
                ),
                **target(row.get("target", "free"), refs),
            )
            if cue:
                step["description"] = cue
            if d == "lap":
                unit, value = "lap", None
            elif d == "remaining":
                check(
                    not depth
                    and not remaining
                    and kind in ("run", "warmup", "cooldown"),
                    "Use one ungrouped remaining step",
                )
                remaining.append((step, kind))
                unit, value = "m", 0
            else:
                match = re.fullmatch(
                    r"(\d{1,6}(?:\.\d{1,5})?)(min|s|mi|km|m|bpm|watts)", d
                )
                check(
                    match, "Use lap, remaining or a number with min/s/mi/km/m/bpm/watts"
                )
                amount, u = match.groups()
                unit, factor = {
                    "min": ("s", 60),
                    "mi": ("m", MILE),
                    "km": ("m", 1000),
                }.get(u, (u, 1))
                value = float(amount) * factor
                check(
                    0
                    < value
                    <= {"s": 86400, "m": 200000, "watts": 3000, "bpm": 250}[unit],
                    "Invalid duration",
                )
            cid, key = ENDS[unit]
            step.update(
                endCondition=dict(
                    conditionTypeId=cid,
                    conditionTypeKey=key,
                    displayOrder=cid,
                    displayable=True,
                ),
                endConditionValue=value,
            )
            for metric in ("m", "s"):
                if unit == metric:
                    totals[kind][metric] += value * (
                        mult - (skip if i == len(rows) - 1 else 0)
                    )
                else:
                    totals[kind]["unknown_" + metric] = True
            result.append(step)
        return result

    steps = emit(spec.get("steps"))
    meters = sum(t["m"] for t in totals.values())
    unknown = any(t["unknown_m"] for t in totals.values())
    miles = spec.get("miles")
    if remaining:
        check(
            miles is not None and not unknown,
            "Cannot compute remaining mileage. Use lap with instructions to finish at total distance",
        )
        step, kind = remaining[0]
        check(type(miles) in (float, int) and 0 < miles <= 200, "Invalid miles")
        delta = miles * MILE - meters
        check(0.01 <= delta <= 200000, "No positive mileage remains")
        step["endConditionValue"] = delta
        totals[kind]["m"] += delta
        meters += delta
    if miles is not None:
        check(
            type(miles) in (float, int)
            and 0 < miles <= 200
            and meters <= miles * MILE + 1
            and (unknown or abs(meters - miles * MILE) <= 1),
            "Scheduled miles conflict with fixed steps",
        )
    sport = dict(sportTypeId=1, sportTypeKey="running", displayOrder=1)
    dto = dict(
        workoutName=spec["label"],
        description=desc,
        sportType=sport,
        workoutSegments=[dict(segmentOrder=1, sportType=sport, workoutSteps=steps)],
    )
    return dto, dict(
        fixed_m=meters,
        total_m=None if unknown else meters,
        total_s=None
        if any(t["unknown_s"] for t in totals.values())
        else sum(t["s"] for t in totals.values()),
        by_type={k: v for k, v in totals.items() if any(v.values())},
        remaining_m=remaining[0][0]["endConditionValue"] if remaining else None,
    )
