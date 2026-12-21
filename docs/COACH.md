# Chronicle Coach

Chronicle does the calculations. A connected ChatGPT client can ask focused questions, interpret the results and prepare a workout. The owner controls two separate actions, saving a session in Plan and sending it to Garmin.

[Start with SentinelX](COACH_SENTINELX.md) · [Dockge and rollback](COACH_DEPLOYMENT.md) · [Skill](../ai/chronicle-api/skills/chronicle-api/SKILL.md) · [Query examples](../ai/chronicle-api/skills/chronicle-api/references/queries.md)

## What runs where

- The existing worker indexes single-session running FITs under `STATE_DIR/coach`. Its separate exporter reuses Chronicle's authenticated Garmin client after each activity cycle. For a cold start it uses Chronicle's normal factory, token cache and login cooldown. With `ENABLE_GARMIN=false`, offline indexing still works.
- The existing API reads the index, the dashboard cache, the latest processed training snapshot, Plan and the Workout Workshop. Queries never log in to a provider. Dashboard and Plan queries work with an empty FIT index.
- ChatGPT uses the connected SentinelX agent, a dedicated Unix socket in the worker and the shared Coach API. Its five named actions provide no command execution, SQL, URL forwarding, arbitrary files or raw locations. Private REST and direct MCP use the same dispatcher with independent authorization. The optional [Drive transport](COACH_DRIVE.md) offers a subset of queries. Neither the indexer nor Drive runs in Gunicorn.
- Existing plan storage, workout definitions, agent drafts, audit log and runtime locks remain in the shared state volume. No new Garmin, Strava or OpenAI credentials are required. All Coach features default off.

## Optional local REST interface

Enable `ENABLE_COACH` and `ENABLE_AGENT_CONTROL_API`. Set the existing Chronicle agent keys privately. All five endpoints use POST with UTF-8 JSON and `X-Chronicle-Agent-Key`, including on loopback. Use only on a trusted network. Keep these endpoints and the regular web UI off public ingress.

| Path under `/agent-control/coach/` | MCP tool | Access | Effect |
| --- | --- | --- | --- |
| `query` | `chronicle_query` | Read | Compute a bounded result |
| `preview` | `chronicle_preview` | Read | Save a temporary agent draft, no Plan or Garmin change |
| `status` | `chronicle_status` | Read | Inspect an existing draft and delivery receipt |
| `apply` | `chronicle_apply` | Distinct write key | Append one approved session |
| `garmin` | `chronicle_garmin` | Distinct write key and delivery enabled | Queue a separate approved upload and schedule request |

For a smoke test in the running API container, use `python -m coach_service.check`. From a trusted local shell with the read key already in its environment, the following example avoids putting it in the command line.

```bash
python - <<'PY'
import json, os, urllib.request
query = {"op":"compare","queries":[{"op":"week"},{"op":"dashboard","days":7,"limit":1}]}
port = int(os.environ.get("API_PORT", "1609"))
request = urllib.request.Request(
    f"http://127.0.0.1:{port}/agent-control/coach/query",
    data=json.dumps(query).encode(),
    headers={"Content-Type":"application/json",
             "X-Chronicle-Agent-Key":os.environ["AGENT_CONTROL_READ_API_KEY"]})
with urllib.request.urlopen(request, timeout=12) as response:
    print(json.dumps(json.load(response), indent=2))
PY
```

Responses contain `version`, `utc`, `revision`, `indexed_at` and `data`. The revision identifies index changes and does not version the independent dashboard or Plan. Inspect `data.error`, per-query errors and `result.error` even with HTTP 200. A missing metric, missing activity or unanswered question cannot establish inactivity. A request with invalid fields or an unavailable range may return 400. Other responses include 401 for a bad key, 403 for disabled writes, 404 for a disabled Coach, 409 for a draft conflict, 413 for an oversized request, 415 for the wrong media type and 503 for unavailability. Responses use `Cache-Control: no-store`.

### Query vocabulary

Run `{"op":"capabilities"}` to discover versions, units, limits and fields. The [examples](../ai/chronicle-api/skills/chronicle-api/references/queries.md) cover each operation. Dates must be ISO calendar dates. Day selection uses Garmin local time, then a FIT offset when available, then the configured timezone. A date for `recent` is an inclusive upper bound. A date for a single run must match exactly. Multiple same-day runs require an opaque string `id` from `recent` or the ambiguity result. Never construct it from an account ID.

| Operations | Interpretation |
| --- | --- |
| `coverage`, `recent`, `week` | Coverage requires `since` and `date`. Week defaults to a rolling seven days through today. Use `calendar:true` for Monday through date or `days` from 1 to 366. |
| `dashboard`, `training`, `plan`, `workouts` | API and MCP only. Dashboard summarizes cached Strava activities and optional Intervals.icu averages. Training projects numeric Garmin values from the last processed activity. Confirm that timestamp. Plan begins on `date` for 1–14 days. Workouts lists existing running definitions, up to 20 per page. |
| `fields`, `laps`, `window`, `samples` | Inspect available channels, up to 12 original laps or 60 sampled rows. Window endpoints are elapsed seconds. Means include samples after `a` through `b`. Samples include both endpoints. Laps retain original timing with rounded analysis boundaries. |
| `curve`, `mile`, `history` | Continuous rolling efforts. Curve ranks mean power or distance over up to 10 durations. Mile tests each recorded start and interpolates the 1609.344 m finish. History ranks one distance or duration over a date range, up to 10,000 runs. Use `days:0` for all indexed history. Standard efforts are cached by normalized FIT digest, decoder, algorithm and metric parameters. |
| `brief`, `timeline` | Brief uses the exact local date and optional part of day. It returns up to four runs with totals and complete-channel means. When no matching FIT exists, it labels dashboard evidence separately. Timeline groups cached activities by calendar week, month or year, including optional Intervals.icu estimates and counts. |
| `reps`, `hills`, `gap` | Reps uses 1–8 ordered nonoverlapping starts or laps within 0.6 s of the requested duration, excluding identified warmup, cooldown, rest and recovery. Confirm lap intent. Hills groups five ordered positions, smoothed height and grade. Examine entry_checks for a difference above 0.5 m/s before comparing performance. GPS stays local. GAP returns the recorded outdoor Garmin average only. |
| `aggregate`, `compare` | Up to 400 runs per aggregate. Non-overlapping 5–600 s blocks, inclusive filters, optional HR lag, independent complete-channel counts, median and inclusive quartiles. Weight equally by block or per-run median. Group by date, week, month, year, run or metric bins. Optional pair returns descriptive regression and correlation on jointly observed values. Compare bundles 1–4 non-nested requests. |
| `progress` | Compare two equal-length, disjoint periods. Stable outdoor blocks must agree with distance and stay within 10% of mean sensor speed. Group by 0.2 m/s and one grade point, then take medians within each run and across runs. Read counts for each channel. Cells are ordered by support. Efficiency ratios describe effort and do not directly measure metabolic cost. |
| `hill_history` | Match recent work laps to earlier laps within a calendar offset, default six months. A greedy, newest-first match uses each prior lap once. It requires the same directed route, entry speed within 0.5 m/s and net grade within 1.5 points. Independent recovery comparisons require matching known rest types. An unmatched effort has no inferred historical result. |
| `peak`, `equivalent` | Compare the recent performance profile with all earlier indexed records. Read dates, valid counts, instrument flags and exposure before interpreting. Mile and 1600 m are different distances. Pace Workshop equivalence uses the closest lookup-table row and reports the rounding difference. Neither estimates a readiness probability. |
| `paces`, `workouts` | Read actual Pace Workshop targets and whether the goal is configured. Inspect an individual library definition with `workout_code` to see the steps, resolved target ranges and Garmin step count. |
| `matched`, `fitness` | Matched compares two 60–7200 s sections of similar duration in 30 s blocks. It requires ordered outdoor positions within 12 m, relative profile within 3 m, grade within one point, speed within 5% and HR within 5 bpm. Inspect exclusions, unknowns and differing equipment or conditions. Fitness describes first versus second half after warmup. HR lag is configurable. Neither result establishes causality. |
| `track`, `treadmill` | Local measured marks or belt logs are required. Keep measured track, 1600 m and rolling mile times separate. Indoor elevation never supplies incline. |
| `load` | Indexed 7/28/42-day volume, longest run, fast seconds at the requested m/s threshold and downhill minutes from 10 s blocks. Streaks count consecutive positive-distance days only with complete coverage. Chronicle adds strength and elliptical moving time plus daily Plan totals. Paired deltas use days with both planned and actual miles. Never add these totals to FIT totals. |

The JSON request budget is 4096 bytes. The analytics result budget is 7500 bytes with an 8192-byte response target including transport wrappers. Responses that exceed the limit request a narrower selection. Split large intervals or request fewer columns. The engine checks an eight-second deadline during scans. End-to-end and storage latency can be longer.

### Reading evidence

`complete` requires a fresh source inventory for each requested day and verified imports. A source failure, stale scan, pending work, unresolved device, changed source or missing file can downgrade coverage. Unknown-day import failures conservatively flag all intervals. The dashboard reconciliation compares local time, distance and duration independently. Dashboard mismatches remain visible and do not establish which source is correct. `indexed_totals` apply only to files on hand. An empty interval yields unknown totals. `days:0` never proves lifetime coverage.

A sampled metric is reported with its valid and expected counts in window quality. Gaps, pauses, backwards distance and impossible jumps prevent whole-window claims. Sparse recordings can support session totals while failing one-second analyses. Grade uses endpoint elevation difference divided by recorded distance. HR recovery after a gap, stop or later effort is suppressed. A peak W window may differ from peak distance. Device temperature is distinct from ambient weather. W per bpm is a ratio of means. Interpret short efforts cautiously. No diagnostic, safety or injury forecast is produced.

## Scheduling and delivery

1. Read the planned day, paces and available workouts. Preview with `date_local`, `planned_miles` and exactly one of `workout_code` or `workout`. Running steps include warmup, run, recovery, rest and cooldown. Repeated groups can contain several distinct steps. Legacy runs expand up to 50 steps. Use structured_run for native groups, lap and sensor endings, numerical targets, cues and mileage reconciliation. Query capabilities with topic workouts for single, calendar and future change examples. The current Plan model attaches structured workouts to `SOS` sessions. The preview expires after 30 minutes.
2. Show the owner the returned date, timezone, steps, targets, additional miles and resulting total. After explicit approval, send `{"draft_id":"<returned draft>","version":"<returned version>","confirmed":true}` to `apply`. Edits, changed targets or changed plans require another preview. Repeating the approved call does not append a second copy. Existing sessions and actuals remain intact.
3. After checking the local save or staged change, obtain separate approval for Garmin. For an existing verified entry, apply stages the change. The worker commits Plan after calendar readback. With `ENABLE_GARMIN=true` and `ENABLE_COACH_GARMIN_SYNC=true`, send the same fields to `garmin` within the approval window. The worker uploads and schedules through Chronicle's current Garmin client. The original UI queue's local identifiers alone cannot prove a Garmin calendar entry.
4. Send `{"draft_id":"<returned draft>"}` to `status`. `queued`, `uploading`, `uploaded`, `scheduling` and `verifying` are intermediate states. For changes, `checking` means remote verification is pending. Only `verified` confirms the requested calendar result, including absence for cancellation. Device delivery is separate. For `needs_review`, inspect the Garmin library and calendar before any further action. A timeout after a send can leave the remote operation successful. The worker does not blindly replay either POST.

## Local operations

Run these in the worker container or from the checkout with `STATE_DIR` set to an isolated private directory. Restrict operator output to the owner.

```bash
python -m coach_service.manage status
python -m coach_service.manage scan
python -m coach_service.manage retry --gid GARMIN_ACTIVITY_ID
python -m coach_service.manage retry --file single-run.fit
python -m coach_service.manage approve FILENAME PREVIOUS_SHA256 CANDIDATE_SHA256
python -m coach_service.manage annotate RUN_ID /private/observations.json
python -m coach_service.manage recovery YYYY-MM-DD --json /private/recovery.json
python -m coach_service.manage recovery YYYY-MM-DD
```

The worker scans every minute. Use `scan` for one offline pass of up to 40 files. Place individual FITs or ZIPs containing one FIT under `STATE_DIR/coach/inbox`. Use normal names for manual files. The `garmin-` prefix belongs to managed, content-addressed downloads. Leave originals in place. Removing the last file withdraws the active result. Corrections with a prior revision require checking the original, replacement and source before approving the exact normalized hash pair from `status`. Ambiguous matches without a pair need source reconciliation. The retry commands requeue failed work without clearing a Garmin rate-limit cooldown.

`annotate` replaces the specified run's entire local observation set. Use `{}` to clear it. Accepted contextual fields include `surface` (road, track, trail, grass, treadmill or mixed), short private `shoe` and `sensor` identifiers, `wind_mps`, `temperature_c`, `dewpoint_c` and `rpe` from 0 to 10. Only matching indicators leave the server for equipment labels. Measured splits, rest, belt logs and treadmill RPE may be returned to authorized clients.

- Track JSON uses `{"track":{"lane":1,"marks_s":[0,20,40,80,160,240,320,321.87],"planned_rest_s":90,"actual_rest_s":95}}`. Times are elapsed at start, 100, 200, 400, 800, 1200, 1600 and 1609.344 m.
- Indoor JSON uses `{"belt":[[0,60,3,1],[60,120,3.5,3]],"calibrated_m":390,"rpe":6}`. Each nonoverlapping interval gives start, end, belt m/s and incline percent.
- Optional recovery uses local-only `STATE_DIR/coach-private/observations.db`. Supply `sleep_h`, `resting_hr`, `hrv_ms`, boolean `swelling` and optional 0–10 ratings named `patellar_before`, `patellar_during`, `patellar_next_morning` or the matching `lateral_` fields. The CLI shows prior 28-day medians and counts. No REST, MCP or Drive query can retrieve this diary. An empty object clears the specified date.

The read-only query vocabulary has no endpoint for file import, correction approval, arbitrary scripts or free-form notes. Keep source files, exports, logs, state backups and access keys out of Git and image contexts.

See [structured running and calendar requests](../ai/chronicle-api/skills/chronicle-api/references/queries.md#structured-running-and-calendars) for native groups, pacing, mileage checks, plan approval and delivery limits.
