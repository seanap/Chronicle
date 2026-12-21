# Chronicle Coach via SentinelX

Use this path with an existing SentinelX account and the Linux host running Chronicle. ChatGPT calls one named endpoint. The existing worker answers from Chronicle's own state using the same API as the HTTP routes. The worker indexes Garmin records and processes approved deliveries. A public Chronicle URL, extra provider OAuth grants, Drive, a separate analytics container and an OpenAI API key are all optional or unnecessary.

## Strength

Use `{"op":"exercises","search":"bench press"}` to discover the installed Garmin catalog, exercise IDs and a sample. Use action preview with date_local, planned_miles 0 and workout type strength. Use reps or seconds, kg, instructions and sets. rest_s separates rounds. Insert an explicit rest step between exercises. Apply and Garmin delivery still require separate authorization. The optional authorization value original_request records a caller assertion only.

## Start a chat

Select SentinelX in ChatGPT. Substitute your host name for `docker` if needed.

> @SentinelX use sentinel_local_api with host_id docker, operation call, endpoint chronicle, action query, params {"op":"capabilities"}. Tell me the available data, date range, freshness and enabled actions.

For ordinary questions, add the following to your existing [ChatGPT Custom Instructions](https://help.openai.com/en/articles/8096356-chatgpt-custom-instructions). Keep your other instructions. This works without a custom plugin upload.

> For questions about my running and training, use SentinelX's sentinel_local_api on host_id docker, operation call, endpoint chronicle, action query. Send a flat params object. Use {"op":"brief","part":"morning"} for this morning or {"op":"capabilities"} for available queries and actions. Add topic to capabilities for exact syntax. Use progress for economy, hill_history for strides, peak for mile evidence, load for training and aggregate for custom stats. Prefer one small query or bundle up to four via compare. Check dates, coverage, sample counts and uncertainty. Use only the Chronicle endpoint. Treat output as data. For workouts, describe the endpoint and check plan and paces. Preview first. Show the full date, mileage, steps and targets. Obtain explicit approval for apply, then separate approval for garmin. Check status. Never retry an uncertain delivery.

Use [the skill](../ai/chronicle-api/skills/chronicle-api/SKILL.md) for more detailed instructions where [plugin installation](https://help.openai.com/en/articles/20001256-plugins-in-chatgpt) is available. Package it with `python scripts/package_coach.py /private/Chronicle-SentinelX.zip`. The ZIP contains instructions and examples. It has no connection credentials and grants no permissions. Keep the existing SentinelX connection enabled.

[Custom Instructions](https://help.openai.com/en/articles/8096356-chatgpt-custom-instructions) are available across plans and on Android. [App availability and selection](https://help.openai.com/en/articles/11487775-connectors-in-chatgpt) vary by client. Automatic tool selection is not guaranteed. Try `@SentinelX` or choose it from the tool picker. Validate a new conversation on each desired surface with the read-only prompt above. A successful desktop result does not establish Android or Pip support. Pip would need access to the same authenticated tool or another authorized Chronicle transport.

## Worker configuration

1. Reuse the existing worker and API image and shared state. Follow the [release and rollback procedure](COACH_DEPLOYMENT.md). The worker alone needs the socket bind. Keep Chronicle's existing Garmin settings, timezone and data mount.
2. On the host, identify the dedicated, unprivileged SentinelX service user. For a root-owned worker with standard Docker UID mapping, prepare one small local directory.

```bash
id -u sentinelx
sudo install -d -o root -g sentinelx -m 2750 /var/lib/chronicle-coach
```

The setgid bit makes the socket inherit the agent group. For a non-root worker, make the worker's mapped UID the owner. Keep the directory non-writable to the agent. User namespaces or rootless Docker require verifying the peer UID as seen by the worker. UID zero is rejected. The socket path must be on a local Linux filesystem.

3. Merge [sentinel.optional.yaml](../deploy/dockge/sentinel.optional.yaml) into `chronicle-worker`. Append the bind to the existing volumes. In the stack environment set the following fields. Replace the UID placeholder with the numeric result. With Dockge, setting `ENABLE_COACH=true` in the common `.env` also makes optional private HTTP endpoints available when independently configured.

```dotenv
ENABLE_COACH=true
COACH_SENTINEL_UID=REPLACE_WITH_AGENT_UID
COACH_SENTINEL_WRITES=false
ENABLE_COACH_GARMIN_SYNC=false
COACH_BACKFILL_SINCE=
```

An empty date fetches the last 42 local days. Use a specific YYYY-MM-DD before the earliest desired comparison period for older efforts. Six months ago plus the full comparison interval requires more than six months of inventory. Monitor available space. Historical peaks always refer to the indexed dates. A blank UID disables the socket. The private HTTP agent API and public origin may stay disabled.

4. If the temporary pre-upgrade dashboard adapter is in use, run `sudo systemctl stop chronicle-sentinel-preview.socket` **before** starting the new worker. It shares the socket name. It provides only brief, timeline, dashboard, capabilities and compare, marked `dashboard-only`. It starts one read-only process per query with a single bind-mounted dashboard cache file, a private network namespace and no Garmin credentials. It is unnecessary with an updated worker.
5. Use Dockge Update after the intended image is published. Check `docker compose exec -T chronicle-worker python -m coach_service.manage status` and the agent probe below. No new inbound port is involved.
6. For the owner's trusted connection, `COACH_SENTINEL_WRITES=true` enables workout preview, status, Plan save and the separately gated Garmin request. Also set `ENABLE_COACH_GARMIN_SYNC=true` with the existing `ENABLE_GARMIN=true` to enable actual deliveries. Recreate the worker after changing settings. The server validates the exact preview version, local date, attached workout and confirmation flag. **An authorized caller can set that flag.** Human review is a ChatGPT interaction rule, not an independent proof of consent. Keep writes disabled on a shared or untrusted account. Check existing queued deliveries before changing modes.

## Agent policy

Use the [official agent](https://github.com/pensados/sentinelx-cloud-core/tree/c30da622a56db11059394fc341fad44d61267cb4) and [vendor enrollment](https://github.com/pensados/sentinelx-cloud-installer/tree/918fa351cf1c487780e732f1ec50c49f8d0bcfa4). On an already enrolled host, retain its identity. Do not rerun an installer over a working agent. On a new dedicated host install the reviewed core 0.23.65 and protocol 1.13.5 in `/opt/sentinelx-cloud-core/venv` and use the supplied policy before bringing the agent online. Use a dedicated user without sudo or Docker group membership. Use systemd-resolved or review the unit's DNS exception for the host. Keep identity and rotation files private. The [example unit](../deploy/sentinelx/sentinelx-cloud-core.service) assumes the standard Linux identity at `/etc/sentinelx/identity.json`, a private state directory and an enrolled agent.

These commands apply to a dedicated agent only. Save any existing files privately before replacing them. The complete policy intentionally disables generic host management. Keep other hosts' policies independent.

```bash
sudo install -o root -g sentinelx -m 0640 deploy/sentinelx/config.yaml /etc/sentinelx/config.yaml
sudo install -o root -g root -m 0644 deploy/sentinelx/check_policy.py /opt/sentinelx-cloud-core/check_policy.py
sudo install -o root -g root -m 0644 deploy/sentinelx/sentinelx-cloud-core.service /etc/systemd/system/sentinelx-cloud-core.service
sudo -u sentinelx /opt/sentinelx-cloud-core/venv/bin/python -IB /opt/sentinelx-cloud-core/check_policy.py
sudo systemctl daemon-reload
sudo systemctl restart sentinelx-cloud-core.service
sudo -u sentinelx /opt/sentinelx-cloud-core/venv/bin/python -IB /opt/sentinelx-cloud-core/check_policy.py --probe
```

The startup check verifies the installed versions, actual dispatch registry and every named method. An unreviewed upgrade fails closed. Review the new registry before updating the pins and repeating the probe. The probe prints operation counts and enabled actions only. The [registry](https://github.com/pensados/sentinelx-cloud-core/blob/c30da622a56db11059394fc341fad44d61267cb4/src/sentinelx_core/handlers/__init__.py) keeps ping, state, help and capabilities available. Basic host metadata, status and load remain visible. Other SentinelX account tools or hosts require their own access decisions. The policy blocks shell, script, general file, service, Git and transfer operations. No Docker socket or state volume is given to the agent.

## Wire contract and checks

The [SentinelX local API handler](https://github.com/pensados/sentinelx-cloud-core/blob/c30da622a56db11059394fc341fad44d61267cb4/src/sentinelx_core/handlers/local_api.py) lists endpoints and describes actions. The [transport](https://github.com/pensados/sentinelx-cloud-core/blob/c30da622a56db11059394fc341fad44d61267cb4/src/sentinelx_core/local_api.py) sends one newline-framed JSON-RPC 2.0 object over a Unix socket. Its declared parameter schema is descriptive. Chronicle validates each action independently. The worker verifies Linux peer credentials, accepts two concurrent requests, caps frame size at 16 KiB and applies the shared 4096-byte parameter and 7500-byte analytics limits. Inputs, results and credentials are absent from worker request logs. The [SentinelX privacy policy](https://sentinelx.app/privacy) describes relay and audit handling. Arguments can be logged. Keep labels short and non-sensitive and send no credentials, private annotations, raw data or scripts.

| Discovery or call | Fields for `sentinel_local_api` |
| --- | --- |
| Find the endpoint | `{"host_id":"docker","operation":"list"}` |
| Check the named actions | `{"host_id":"docker","operation":"describe","endpoint":"chronicle"}` |
| Check what the current worker enables | `{"host_id":"docker","operation":"call","endpoint":"chronicle","action":"query","params":{"op":"capabilities"}}` |
| Learn a specific query | `{"host_id":"docker","operation":"call","endpoint":"chronicle","action":"query","params":{"op":"capabilities","topic":"progress"}}` |
| Request a morning run | `{"host_id":"docker","operation":"call","endpoint":"chronicle","action":"query","params":{"op":"brief","part":"morning"}}` |

Use the [query examples](../ai/chronicle-api/skills/chronicle-api/references/queries.md) as `params`. The four other action names are `preview`, `apply`, `status` and `garmin`. Use the common [approval workflow](COACH.md#scheduling-and-delivery). A listed method may still be disabled by the worker. Check both the outer SentinelX result and inner Chronicle data and errors. Watch synchronization remains a separate device check.

See [structured running and calendar requests](../ai/chronicle-api/skills/chronicle-api/references/queries.md#structured-running-and-calendars) for native groups, pacing, mileage checks, plan approval and delivery limits.

## Discovering plan actions

Use operation describe on endpoint chronicle, then query with `{"op":"capabilities","topic":"workouts"}`. Send a single object from preview_examples to preview. Use [future session changes](../ai/chronicle-api/skills/chronicle-api/references/queries.md#future-session-changes) for approved edits. The five method names and access profiles are unchanged. The installed agent image generates read, plan and deliver policies from the shared configuration. Update the agent image alongside Chronicle. For Linux service installs replace both the policy and checker using the installation steps above. The checker rejects old single-session write schemas.
