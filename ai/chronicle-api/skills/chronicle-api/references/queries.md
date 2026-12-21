# Request guide

Pass each object in `params` to the SentinelX endpoint `chronicle` with operation `call` and action `query`. For direct MCP pass it to `chronicle_query`. Replace illustrative IDs and dates with the requested selections. All dates are local. Plan starts on its date. Other intervals end on theirs.

| Question | Arguments |
|---|---|
| Strength catalog and preview format | `{"op":"exercises","search":"plank"}` |
| Today before noon, including dashboard fallback | `{"op":"brief","part":"morning"}` |
| Calendar training history even without FIT | `{"op":"timeline","group_by":"month","days":365,"limit":12}` |
| Compare economy at similar speeds and grades | `{"op":"progress","days":28,"months_ago":6,"lag_s":15,"cols":["hr","m_per_beat","gct","spm","W_per_bpm"],"min_runs":2}` |
| Find earlier 20 s work laps on the same hill | `{"op":"hill_history","duration":20,"months_ago":6,"days":28}` |
| Recent vs earlier performance and mile goal | `{"op":"peak","days":28,"target_s":300}` |
| Fitness evidence from race tables | `{"op":"equivalent","distance":"1mi","race_time":"4:59"}` |
| Configured training targets | `{"op":"paces"}` |
| Speed bands and paired mechanics by run | `{"op":"aggregate","since":"2025-01-01","date":"2025-01-31","weight":"run","block_s":60,"cols":["spm","gct"],"pair":["speed","gct"],"stats":["median"],"group_by":"speed","bins":[2,3,4,5,6]}` |
| What is indexed through a date? | `{"op":"recent","date":"2025-01-15","limit":4}` |
| Is the period complete? | `{"op":"coverage","since":"2025-01-01","date":"2025-01-15"}` |
| Which activities are already in Chronicle? | `{"op":"dashboard","days":28,"limit":5}` |
| Which Garmin metrics were last processed? | `{"op":"training"}` |
| Compare two rolling weeks | `{"op":"compare","queries":[{"op":"week","date":"2025-01-12"},{"op":"week","date":"2025-01-05"}]}` |
| Monday through date | `{"op":"week","calendar":true,"date":"2025-01-15"}` |
| Planned miles, actuals and impact exposure | `{"op":"load","date":"2025-01-15","fast_mps":5}` |
| Which data channels are usable? | `{"op":"fields","id":"1000000000"}` |
| Discover manual lap boundaries | `{"op":"laps","id":"1000000000","limit":8,"offset":0}` |
| Compare hill repeats and group by direction | `{"op":"hills","id":"1000000000","duration":20}` |
| Examine verified starts | `{"op":"reps","starts":[60,180],"duration":20,"sensitivity":true,"cols":["W","spm","gct","step"]}` |
| Check speed lag near a peak | `{"op":"samples","a":58,"b":83,"cols":["W","speed","spm"]}` |
| Compare sustained power windows | `{"op":"curve","by":"W","seconds":[5,20,60,180,300]}` |
| Fastest rolling mile and pacing | `{"op":"mile","cols":["W","hr","spm","step","gct"]}` |
| Measured lane and marked times | `{"op":"track","id":"1000000000"}` |
| Recorded grade-adjusted speed | `{"op":"gap","id":"1000000000"}` |
| Belt speed and incline | `{"op":"treadmill","id":"1000000000"}` |
| Best rolling effort in indexed history | `{"op":"history","days":365,"distance_m":1609.344}` |
| Best distance in 60 seconds | `{"op":"history","days":90,"seconds":60,"by":"m"}` |
| Mid-run dynamics | `{"op":"window","id":"1000000000","a":120,"b":180,"cols":["hr","W","gct","balance","vr"]}` |
| Descriptive drift after warmup | `{"op":"fitness","warmup_s":600,"lag_s":15,"cols":["hr","W","spm","gct","step"]}` |
| Compare matched outdoor sections | `{"op":"matched","segments":[{"id":"1000000000","a":60,"b":360},{"id":"1000086400","a":120,"b":420}],"lag_s":10}` |
| Mechanics on a grade within an HR band | `{"op":"aggregate","since":"2025-01-01","date":"2025-01-31","block_s":30,"exclude_m":1609,"filters":{"grade_pct":[6,9],"hr":[150,160]},"cols":["W","W_per_bpm","spm","gct","step"],"stats":["median","p25","p75"]}` |
| Upcoming week | `{"op":"plan","date":"2025-01-15","days":7}` |
| Existing running workouts | `{"op":"workouts","offset":0,"limit":10}` |

Use up to four non-nested queries inside compare. Use history with 28, 90, 365 or 0 days for all indexed history. Narrow intervals after a time or size limit. All elapsed boundaries are integer seconds since session start. Samples include both endpoints and up to 60 rows. Window measurements use the preceding second. Aggregate uses complete nonoverlapping blocks, inclusive filters, independent channel counts and equal weight per block. Inspect valid fractions and counts. W per bpm is a ratio of means. The matched operation uses ordered outdoor positions locally and returns only comparisons. Check unknown or differing conditions before discussing changes.

Track and treadmill require local observations. No measured marks means no official mile time. A single recorded Garmin GAP average cannot establish a particular peak. A null result can indicate missing channels, an interruption or incomplete evidence. Never fill in missing values.

Progress compares per-run medians within 0.2 m/s speed and one percentage point grade bands. Read the returned column names and independent counts. Select baseline as an earlier inclusive end date, months_ago as an earlier calendar offset, or omit both for the preceding period. Hill history defaults to six months. For hills inspect entry_checks before interpreting a terrain group. Peak is indexed evidence. Equivalent uses a lookup table. Neither certifies readiness.

## Workout actions

Ask for a saved definition with `{"op":"workouts","workout_code":"existing-code"}`. Preview accepts a code or a structured running workout. A mixed set can use `{"date_local":"2030-05-03","planned_miles":4,"workout":{"label":"Mixed intervals","steps":[{"type":"warmup","duration":"10min"},{"repeat":3,"steps":[{"type":"run","duration":"400m","target":"P($interval)"},{"type":"recovery","duration":"60s"}]},{"type":"cooldown","duration":"5min"}]}}`. Use the actual date, planned mileage and approved targets. A step can also specify repeat plus recovery, for example `{"type":"run","duration":"20s","repeat":5,"recovery":"90s"}`. Legacy run expands up to 50 steps. structured_run allows 50 native nodes, with 1–30 children per list. Saving and Garmin delivery each need their own approval.

## Draft examples

For `chronicle_preview`, supply an actual future local date or today and replace the workout code with one from the library.

```json
{"date_local":"2030-01-15","planned_miles":4,"workout_code":"example"}
```

A new structured running workout can use seconds, minutes, metres, kilometres or miles. Each repeat includes its listed recovery. Targets use Chronicle's existing pace references or heart rate zones. The owner sets planned miles separately for time-based workouts.

```json
{"date_local":"2030-01-15","planned_miles":4,"workout":{"label":"Track intervals","steps":[{"type":"warmup","duration":"10min"},{"type":"run","duration":"400m","repeat":4,"recovery":"60s"},{"type":"cooldown","duration":"1mi"}]}}
```

Respect the returned expiration. Request status with the returned draft ID only. Follow the approval sequence in SKILL.md before any plan or calendar change.

## Structured running and calendars

Use query op capabilities with topic workouts. Use preview with a single date_local, planned_miles and workout, or this compact plan. Replace dates with future local dates.

```json
{
  "templates": [
    {"type":"structured_run","label":"Track","description":"Flat track. Keep shoulders relaxed.",
     "refs":{"pace:MP":420},
     "steps":[
       {"type":"warmup","duration":"1mi"},
       {"repeat":8,"between_only":true,"steps":[
         {"type":"run","duration":"800m","target":"pace:$MP"},
         {"type":"recovery","duration":"400m"}
       ]},
       {"type":"cooldown","duration":"remaining"}
     ]},
    {"type":"structured_run","label":"Easy","steps":[{"type":"run","duration":"remaining","target":"free"}]}
  ],
  "calendar":[["2030-01-07",0,9],["2030-01-08"],["2030-01-09",1,5]]
}
```

Each row holds local date, zero-based template index and session miles. A date alone annotates rest in the preview only. Existing workout codes can replace template objects. Use one row per date and up to 42 rows within 4096 bytes. Preview additional same-day sessions separately after applying the first. Read plan first. New miles add to existing mileage. Only include approved optional sessions.

Review templates with the athlete alongside calendar totals. Use a single preview for detailed calculations per step type. A null total means unknown. Show instructions and resolve ambiguities before approval. One approved parent draft_id and version covers every listed session for apply. Obtain explicit Garmin authorization for the plan and call garmin separately with that same pair and confirmed true. Use status with the parent draft_id. Rows show date, local state and remote state. Changes commit per session. Inspect partial results before proceeding. Never replace an uncertain delivery. Verified means calendar ID and date matched, with watch sync still untested.

### Running fields

- Use warmup, run, rest, recovery or cooldown. Duration accepts s, min, m, km, mi, lap (manual), bpm or watts (threshold, no explicit crossing direction). Use instructions for names and cues up to 128 characters, description for context up to 512. Include terrain, discretion, ranges and drill links here. These fields go to Garmin. Watch display varies.
- Native groups allow two levels and 2–30 repetitions. between_only skips the last recovery or rest. Device support for nested groups, skip flags, sensors and power varies. Confirm compatibility before sending. Chronicle cannot detect the watch model here.
- Targets include free, bpm:z1 through z5, watts:z1 through z7, rpm:170-180 (running cadence), watts:250, bpm:140-150 and pace:420-430 (seconds/mile). Supply athlete refs such as {"pace:HM":400,"watts:CP":300}. Use pace:$HM+15, pace:$HM+10..$HM+15 or watts:$CP*90%. Percentages scale the stated unit. Use one step per progression segment. Use {"pace:configuredMP":"goal"} with pace:$configuredMP only for a saved marathon goal. Other references are explicit snapshots. Never substitute predictions or default legacy pace tables.
- One ungrouped remaining warmup, run or cooldown fills a fixed-distance session. A 1 m rounding tolerance applies. Time, sensor and lap steps make distance uncertain. Use lap with a cue to finish at the daily total if approved. Optional strides within mileage and flexible finishes require instructions and athlete discretion. No automatic conditional branches.
- The worker checks the visible Garmin calendar for structured runs before upload. An occupied workout date or unreadable calendar requires review. This cannot exclude concurrent edits or hidden adaptive plans. Future Coach sessions support the changes below.

## Future session changes

1. Call query with `{"op":"capabilities","topic":"workouts"}`. Copy one object from preview_examples. For changes, first read `{"op":"plan","date":"2030-01-07","days":1}` with the requested local date. Copy the exact ordinal and workout_code. Clarify which session if needed. Inspect the definition with op workouts and workout_code.
2. Use action preview with one of these objects. Substitute the actual session values. For modify or replace, provide the entire desired session, including unchanged cues and targets. A replacement may use planned_miles plus an existing workout_code instead of workout.

```json
{"change":"modify","date_local":"2030-01-07","ordinal":1,"workout_code":"coach-example","replacement":{"planned_miles":4,"workout":{"type":"structured_run","label":"Easy","steps":[{"type":"run","duration":"remaining","target":"free"}]}}}
```

```json
{"change":"reschedule","date_local":"2030-01-07","ordinal":1,"workout_code":"coach-example","to_date":"2030-01-09"}
```

```json
{"change":"cancel","date_local":"2030-01-07","ordinal":1,"workout_code":"coach-example"}
```

3. Only future Coach-created sessions with no actuals or linked activities qualify. Move to an empty date. Cancel and delete both remove one planned occurrence. Preserve the reusable Garmin library workout because it may be scheduled elsewhere. Do not promise template deletion.
4. Show original and proposed dates, mileage, workout and exact Garmin effects. Use the returned draft_id and version with confirmed true only after approval. For a local session, apply commits immediately. For garmin_required true, apply stages the change. Obtain explicit approval for the Garmin change and call garmin with the same pair and confirmed true. Never send raw Garmin IDs.
5. Poll status with the change draft_id. For managed changes wait for verified and plan_changed true. Re-read both affected dates. A replacement schedules and verifies the new entry before removing the old occurrence. During checking, wait. If needs_review reports no write, refresh and propose a corrected change. If the result is uncertain, do not send another write. A matching calendar response cannot establish device sync.
