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

Ask for a saved definition with `{"op":"workouts","workout_code":"existing-code"}`. Preview accepts a code or a structured running workout. A mixed set can use `{"date_local":"2030-05-03","planned_miles":4,"workout":{"label":"Mixed intervals","steps":[{"type":"warmup","duration":"10min"},{"repeat":3,"steps":[{"type":"run","duration":"400m","target":"P($interval)"},{"type":"recovery","duration":"60s"}]},{"type":"cooldown","duration":"5min"}]}}`. Use the actual date, planned mileage and approved targets. A step can also specify repeat plus recovery, for example `{"type":"run","duration":"20s","repeat":5,"recovery":"90s"}`. The expanded workout is capped at 50 steps. Saving and Garmin delivery each need their own approval.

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
