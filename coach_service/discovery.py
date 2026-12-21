"""Small first response, exact parameter help on demand. No fabricated sensor availability."""

import datetime as dt

from .dashboard import DASHBOARD_GUIDE
from .engine import OPS, capabilities
from .fit import DECODER, TZ
from .metrics import ALGORITHM, FIELDS, UNITS
from .store import setting, utc

CONTEXT = {"dashboard", "timeline", "workouts", "training", "plan", "paces", "equivalent"}
GUIDE = {
    **DASHBOARD_GUIDE,
    "exercises":"Search Garmin strength exercises by search, primary muscle or equipment. Preview workout type strength with planned_miles 0. Use exact exercise IDs.",
    "capabilities": "Omit topic for actual available operations and channels. Supply topic=operation for parameters and an example.",
    "fields": "Sensor counts and fractions for one run, including channels absent from FIT.",
    "recent": "Through date or latest indexed, limit 1–15. Use returned id for single-run detail.",
    "week": "Rolling days 1–366 through date (default 7) or calendar=true for Monday through date. Indexed running totals only.",
    "laps": "One run. offset 0+, limit 1–12. FIT elapsed lap boundaries and complete channel means.",
    "coverage": "Required since and date inclusive. Reconcile indexed runs, import errors, source inventory and dashboard where available.",
    "window": "One run. a and b are elapsed bounds (a,b] for samples. Both endpoints are needed. Omit for full run.",
    "curve": "One run. by W (power) or m (distance), seconds = list of 1–10 durations. Optional elapsed bounds a,b.",
    "mile": "One run. Fastest rolling 1609.344 m inside a,b with interpolated finish, splits and fade.",
    "samples": "One run. Elapsed seconds a through b inclusive, up to 60 rows. Omits GPS. Request only needed cols.",
    "reps": "One run. duration 5–1800 s, optional 1–8 non-overlapping starts in elapsed s, otherwise match work laps. sensitivity=true shifts boundaries by ±2 s.",
    "hills": "One run. As reps, with automatic sensitivity and same-direction outdoor terrain grouping.",
    "aggregate": "Required since and date inclusive. Nonoverlapping block_s 5–600. Inclusive filters on block means. Optional warmup_s, exclude_m, lag_s for delayed HR. weight block or run (per-run median). group_by day/week/month/year/run or metric with 2–13 ascending bins edges. Optional pair [x,y] computes Pearson r and regression. surface any/outdoor/indoor. Group limit 1–12, offset 0+.",
    "compare": "queries = 1–4 independent named query objects. No nesting. For actual changes use progress or matched.",
    "load": "Training context for 7/28/42 days. fast_mps 0–12, default 5. Includes Plan and other sports in Chronicle.",
    "history": "Best by duration (seconds 1–86400 with by W or m) OR distance_m 50–100000. days 1–36500 or 0 for indexed history.",
    "fitness": "Within-run halves after warmup_s 0–7200 (default 600), lag_s 0–90 for HR, optional a,b.",
    "matched": "Two segments [{id,a,b},{id,a,b}] of 60–7200 s within 5 s of equal length. Pair 30 s blocks matching ordered outdoor GPS, grade, HR and speed. lag_s 0–90.",
    "track": "Local measured lane and track marks required. Compares true mile splits including the final 9.344 m.",
    "treadmill": "Requires local belt speed and incline annotations. Optional lag_s 0–90 for HR.",
    "gap": "Show recorded grade-adjusted speed only if Garmin source and metadata support it.",
    "workouts": "Preview workout type structured_run with label, description, refs (e.g. pace:MP = athlete seconds/mile), steps {type:run,duration:1mi,target:pace:$MP+15,instructions:cue}. Also lap, remaining, 150bpm, 250watts, min/s/m/km. Targets free, bpm:z2, watts:200-230, rpm:180, pace:420-430. Groups {repeat:8,steps:[...],between_only:true} end with recovery. Bulk preview {templates:[workout or code],calendar:[[YYYY-MM-DD,index0,miles],[restDate]]}. Existing running workout codes and labels. offset 0+, limit 1–20. Instead supply workout_code to inspect its steps, resolved targets and Garmin step count.",
    "paces": "Named training targets from Chronicle Pace Workshop. Check configured before using a default.",
    "equivalent": "Pace Workshop race equivalency table. distance 1mi/2mi/5k/10k/15k/10mi/hm/marathon. race_time M:SS or H:MM:SS. Not a readiness score.",
    "training": "Latest Chronicle training snapshot, with its own timestamp. No historical or on-demand provider fetch.",
    "plan": "days 1–14 starting on date. Planned, actual and scheduled sessions. No writes.",
    "progress": "Stable outdoor blocks matched by speed and grade. days 1–180 per cohort (default 28), end on date vs preceding period or previous end baseline or months_ago 1–240. No overlap. block_s 30–600, warmup_s 0–7200, HR lag_s 0–90. Up to 8 cols, inclusive filters, min_runs per side, offset and limit 1–8.",
    "hill_history": "Outdoor work laps of duration 5–120 s (default 20). days 1–180 through date vs same length ending months_ago 1–240 (default 6) or baseline. No overlap. min_grade_pct 0–40 (default 2), limit 1–8 example pairs.",
    "peak": "Rolling bests and mile evidence in days 1–366 (default 28) through date vs earlier indexed runs. target_s 120–3600 for a mile. surface outdoor (default), indoor or any.",
}


def _example(op, today):
    dates = {"date": str(today), "since": str(today - dt.timedelta(days=27))}
    opts = {
        "capabilities": {"topic": "progress"},
        "exercises": {"search":"plank"},
        "brief": {"part": "morning"},
        "timeline": {"days": 180, "group_by": "month"},
        "recent": {"limit": 2},
        "coverage": dates,
        "equivalent": {"distance": "1mi", "race_time": "4:59"},
        "curve": {"by": "m", "seconds": [20, 60, 300]},
        "reps": {"duration": 20, "sensitivity": True},
        "samples": {"a": 10, "b": 29, "cols": ["hr", "W", "gct"]},
        "window": {"a": 60, "b": 120, "cols": ["W", "hr", "spm", "gct"]},
        "aggregate": {
            **dates,
            "block_s": 60,
            "filters": {"grade_pct": [-1, 1]},
            "cols": ["gct", "spm", "W_per_bpm"],
            "weight": "run",
            "group_by": "speed",
            "bins": [2, 3, 4, 5, 6],
            "pair": ["speed", "gct"],
            "stats": ["median"],
        },
        "compare": {"queries": [{"op": "week"}, {"op": "training"}]},
        "history": {"days": 365, "distance_m": 1609.344},
        "peak": {"days": 28, "target_s": 300},
        "matched": {"segments": [{"id": "1", "a": 60, "b": 300}, {"id": "2", "a": 60, "b": 300}]},
        "fitness": {"warmup_s": 300, "lag_s": 15},
        "hill_history": {"months_ago": 6, "duration": 20},
        "progress": {"days": 28, "months_ago": 6, "cols": ["hr", "W_per_bpm", "spm", "gct"]},
    }
    return {"op": op, **opts.get(op, {})}


def discover(c, q, context):
    today = dt.datetime.now(TZ).date()
    base = capabilities()
    if "topic" in q:
        key = q["topic"]
        if key not in OPS:
            raise ValueError()
        out = dict(
            operation=key,
            available=bool(context or key not in CONTEXT),
            parameters=sorted(OPS[key]),
            help=GUIDE[key],
            example=_example(key, today),
            today=str(today),
            timezone=TZ.key,
        )
        if key=="workouts":
            date=str(today+dt.timedelta(days=2))
            next_date=str(today+dt.timedelta(days=3))
            run=dict(type="structured_run",label="Easy",steps=[dict(type="run",duration="remaining",target="free")])
            selection=dict(date_local=date,ordinal=1,workout_code="REPLACE_FROM_PLAN")
            out["preview_examples"]=dict(
                single=dict(date_local=date,planned_miles=5,workout=run),
                bulk=dict(templates=[run],calendar=[[date,0,5],[next_date]]),
                replace=dict(**selection,change="replace",replacement=dict(planned_miles=4,workout=run)),
                move=dict(**selection,change="reschedule",to_date=next_date),
                cancel=dict(**selection,change="cancel"))
            out["rules"]=[
                "Send one example as preview params, no op. Choose real dates. Use plan query for date_local, ordinal and workout_code. Only future Coach sessions without actuals. modify uses replace format. delete removes one occurrence like cancel, never the library.",
                "Bulk up to 42 distinct dates and 4096 bytes. Templates are workout objects or codes. Calendar rows use zero-based index and session miles. Rest annotations do not change Plan.",
                "Types warmup/run/recovery/rest/cooldown. Free-text instructions on steps, description on workout. Native groups nest twice, 2-30 repeats. One remaining step only with fixed distances. For unknown distance use lap with a finish cue.",
                "Use explicit refs like pace:HM in seconds/mile or pace:configuredMP set to goal. Target pace:$HM+10..$HM+15 or watts:$CP*90%. Never infer athlete paces. Confirm device support.",
                "Show preview. After explicit approval call apply with draft_id, version and confirmed true. For verified edits apply stages only. Separately authorize garmin with same params. Poll status with draft_id only. Check each row, plan_changed and verified. Never repeat uncertain delivery."
            ]
        if "id" in OPS[key]:
            out["selection"] = (
                "Exact id or date. Omit both for latest indexed. Multiple runs on one date require id."
            )
        if "cols" in OPS[key]:
            allowed = (
                base["filters"]
                if key in ("progress", "aggregate")
                else FIELDS + (["W_per_bpm"] if key == "matched" else [])
            )
            out["cols"] = {k: UNITS[k] for k in allowed}
        if key == "aggregate":
            out["stats"] = base["stats"]
        if key in ("aggregate", "progress"):
            out["filters"] = (
                "Object keyed by metric with inclusive numeric [min,max] bounds. Missing never qualifies."
            )
        return out
    if context is None:
        base["operations"] = [k for k in base["operations"] if k not in CONTEXT]
    prefix = f"{DECODER}:{ALGORITHM}:"
    total, first, last, known = c.execute(
        """SELECT count(*),min(json_extract(meta,'$.date')),
          max(json_extract(meta,'$.date')),count(cache.key) FROM runs LEFT JOIN cache ON cache.key=?||runs.hash""",
        (prefix,),
    ).fetchone()
    counts = dict(
        c.execute(
            """SELECT j.value,count(*) FROM runs JOIN cache ON cache.key=?||runs.hash
                            JOIN json_each(cache.result,'$.channels') j GROUP BY j.value""",
            (prefix,),
        )
    )
    base.update(
        today=str(today),
        index=dict(
            runs=total,
            dates=[first, last],
            surveyed=known,
            runs_with_channel=counts,
            last_scan=utc(int(setting(c, "last_scan", 0))),
            source_checked=utc(int(setting(c, "inventory_success", 0))),
            pending=int(setting(c, "scan_backlog", 0)),
        ),
        start="Use brief for today, progress for economy, hill_history for strides, peak for a mile or bests, load for training, aggregate for custom stats. For structured runs, bulk calendars and future changes ask capabilities topic workouts. Use exercises for strength planning. Ask capabilities with topic=operation for exact keys and example.",
        dates="Local YYYY-MM-DD. Through date inclusive, except plan starts on date. brief never substitutes another day.",
    )
    if context:
        base["other_sources"] = (
            "dashboard/timeline use cached Strava and optional Intervals, training uses cached Garmin, plan and workouts use Chronicle."
        )
    return base
