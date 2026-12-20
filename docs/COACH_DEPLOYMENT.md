# Deploy Coach on the existing Chronicle stack

The release path stays GitHub Actions → Docker Hub → Dockge Update. A change in the checkout does not update the server. Keep the existing worker and API on the same image and persistent state. For ChatGPT use [SentinelX](COACH_SENTINELX.md) with the existing worker. Private HTTP, direct MCP and outbound Drive are independent options.

## 1. Check a candidate before release

Use a clean review of the actual changes, including new files. CI runs the Python test suite and builds an isolated image for a local health and privacy check. The existing publish job depends on the test job. A push to the default branch can update `seanap/chronicle:latest` immediately. Do not use a merge, push or manual workflow dispatch as a staging test. The publication job builds separately, so its registry digest must be checked after release.

From a Linux development checkout with Docker, Compose and Python 3.12, these commands use synthetic data and an isolated Compose project. They do not publish an image.

```bash
python -m pip install -r requirements-test.txt
python -m pip check
python -m unittest discover -s tests -p 'test_*.py' -v
work=$(mktemp -d)
python scripts/build_context.py "$work/context"
docker build -t chronicle:coach-candidate "$work/context"
python scripts/verify_candidate.py chronicle:coach-candidate
```

To rehearse rollback, first build the known prior checkout separately as a local tag. Append `--previous chronicle:coach-baseline` to the verification command. The verifier removes host ports, disables networking and pulls, checks image layers against the checkout, starts one API and worker as an unprivileged user, verifies consent and a query, indexes a synthetic matched activity, checks Plan persistence and verifies restoration. Never use real environment files or state for that drill. For the optional performance test use `python -m scripts.benchmark_coach`.

## 2. Compare the existing Dockge stack

[compose.yaml](../deploy/dockge/compose.yaml) is a reference made from the repository Compose file. It removes the two build sections and selects `seanap/chronicle:latest` for both services. If your stack already pulls that image, **keep the current Compose file**. Keep service names, project name, volumes, UID/GID, networks, port mappings, commands, health checks, restart policy and any custom setup settings. Review the actual configuration privately.

- Confirm the worker and API see the same writable state directory, typically `./data:/app/state` with `STATE_DIR=state` under `/app`. Preserve the API's existing setup file mount. Never mount this checkout over `/app`.
- Keep one worker. The worker schedules the index and Garmin exports. The API serves queries. No new service, exposed port, model, OpenAI key or Google credential is needed for analytics.
- Keep all existing Strava, Garmin and other provider settings intact. Ensure there is room for originals, an SQLite index and a full backup. Store private state outside Git.

### Configure the worker for SentinelX

See [the SentinelX guide](COACH_SENTINELX.md) for the agent policy and socket directory. Add the directory bind from [the worker override](../deploy/dockge/sentinel.optional.yaml) to the existing worker. Set `ENABLE_COACH=true` and `COACH_SENTINEL_UID` to the numeric UID of the agent as seen by the worker. Leave `COACH_SENTINEL_WRITES=false` and `ENABLE_COACH_GARMIN_SYNC=false` until you intend to allow those operations. SentinelX needs no HTTP key, ingress, new provider login or Drive credential.

Set `COACH_BACKFILL_SINCE` to the earliest desired local day in `YYYY-MM-DD`. Leaving it empty covers the last 42 local days initially. `COACH_TZ` defaults to `TIMEZONE` or America/New_York. Match Plan dates.

### Optional private REST and direct MCP

Merge these fields into the existing stack environment. Preserve any existing agent keys. For a fresh key use a password manager or run `openssl rand -hex 32` on a private terminal for each missing key. Save the results directly into the private environment and password manager. Keep the two keys distinct. Leave the write key empty during the initial read-only phase if there is no existing writer. A configured write key already authorizes other Chronicle agent actions. Keep the control API private.

```dotenv
ENABLE_COACH=true
ENABLE_AGENT_CONTROL_API=true
AGENT_CONTROL_READ_API_KEY=
AGENT_CONTROL_WRITE_API_KEY=
COACH_BACKFILL_SINCE=
COACH_TZ=
COACH_PUBLIC_ORIGIN=
COACH_MCP_WRITES=false
ENABLE_COACH_GARMIN_SYNC=false
```

**Fill the read key before starting.** Do not replace populated lines with blanks.

### Check inventory progress

With Garmin enabled, the worker checks recent inventory first. Other slices cover at most seven days per pass with a five-minute spacing during backfill. It prioritizes matched activities, downloads at most three due originals per minute and persists backoff. After repeated failures it quarantines work for owner review. A source interruption does not stop local indexing. Observe `python -m coach_service.manage status` inside the worker for backlog and failed items.

## 3. Verify the release and protect the current install

Do this **only after an approved release**. In GitHub Actions, verify that the tests and Docker Publish job succeeded for the intended commit. Check the commit tag and the registry manifest digest reported by that run. On the Docker host, confirm that the digest for `latest` is still that exact release. The [Docker pull documentation](https://docs.docker.com/reference/cli/docker/image/pull/) explains digest pinning.

Use a private Linux shell in the existing Dockge stack directory. The following commands assume `compose.yaml`, `.env`, `./data` and the reference service names. Match actual filenames, bind mounts, named volumes and project options before running them. `docker compose ps` must show the running stack. Never create a second project pointing to the same data.

```bash
set -eu
umask 077
docker compose config --quiet
docker compose ps
backup="$HOME/chronicle-backups/$(date -u +%Y%m%dT%H%M%SZ)"
mkdir -p "$backup"
for service in chronicle-worker chronicle-api
do
    cid=$(docker compose ps -q "$service")
    test -n "$cid"
    image=$(docker inspect --format '{{.Image}}' "$cid")
    printf '%s\n' "$image" > "$backup/$service.image"
    docker image inspect --format '{{range .RepoDigests}}{{println .}}{{end}}' "$image" > "$backup/$service.digests"
    cat "$backup/$service.digests"
    grep -q 'seanap/chronicle@sha256:' "$backup/$service.digests"
done
printf 'Private backup directory %s\n' "$backup"
docker buildx imagetools inspect seanap/chronicle:latest
```

Record the directory and the previous digest for each **running** container. Include any optional service in the same check. If Docker has no repository digest for the prior local image, preserve it with `docker image save` and a local rollback tag before updating. Confirm that the previous digests are available. Do not prune images. If the displayed manifest differs from the intended Actions release, stop and resolve the discrepancy. Use the approved manifest digest below, including its `sha256:` prefix.

```bash
target='seanap/chronicle@sha256:REPLACE_WITH_APPROVED_MANIFEST_DIGEST'
docker pull "$target"
expected=$(docker image inspect --format '{{.Id}}' "$target")
printf '%s\n' "$expected" > "$backup/expected.image"
```

Schedule a short maintenance window. Finish pending activity processing and Garmin requests. Keep a copy of the original environment **before editing settings**. Stop all writers while copying SQLite databases and their sidecar files. Include any other mounted state directories, Compose overrides and optional Drive state in a protected backup. Use equivalent volume snapshots for named volumes. The commands below cover the reference two-service bind-mount layout.

```bash
docker compose stop
tar -cpf "$backup/stack.tar" compose.yaml .env data
tar -tf "$backup/stack.tar" > "$backup/contents"
sha256sum "$backup/stack.tar" > "$backup/stack.sha256"
sha256sum -c "$backup/stack.sha256"
```

If backup fails, keep the old configuration and use `docker compose start` to resume the stopped containers. Otherwise make the environment changes above, run `docker compose config --quiet` and use **Update** in the existing Dockge stack. Verify it pulls and recreates both roles. If it stays stopped, start that same stack. No local build or second deployment is needed.

## 4. Verify after Dockge Update

```bash
expected=$(cat "$backup/expected.image")
docker compose ps
for service in chronicle-worker chronicle-api
do
    cid=$(docker compose ps -q "$service")
    test "$(docker inspect --format '{{.Image}}' "$cid")" = "$expected"
    docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' "$cid"
done
docker compose exec -T chronicle-api python -c 'import urllib.request; print(urllib.request.urlopen("http://127.0.0.1:1609/ready", timeout=5).status)'
docker compose exec -T chronicle-worker python -m coach_service.manage status
```

Both services should be running and any configured health checks should become healthy. Adjust the private port above if needed. Check for HTTP 200. Allow the first index pass to finish. For SentinelX run `sudo -u sentinelx /opt/sentinelx-cloud-core/venv/bin/python -IB /opt/sentinelx-cloud-core/check_policy.py --probe`, then query capabilities and a recent run through the connected app. For optional REST use `docker compose exec -T chronicle-api python -m coach_service.check --require-data` after the first confirmed import. Review backlog, stale or failed inventory and coverage. Compare a known activity, its date, laps and totals with the original. Check that worker restart retains the same run without duplicate jobs. Check the dashboard, Plan and setup pages on the LAN.

Keep `ENABLE_COACH_GARMIN_SYNC=false` until local saves, review and readback look correct. For SentinelX saves enable `COACH_SENTINEL_WRITES`. For HTTP writes use a separate write key. Enable Garmin delivery only with explicit owner intent and the existing `ENABLE_GARMIN=true` login. Review the exact date and workout before each approval. For a live test check the resulting Garmin calendar directly. A verified remote entry does not confirm delivery to a watch.

## 5. Optional direct MCP for web ChatGPT

The private REST API works independently. A skill supplies instructions. Web ChatGPT also needs access to your server. Use a private custom MCP connection if your plan and workspace support it. See [OpenAI connection instructions](https://developers.openai.com/plugins/deploy/connect-chatgpt), [authentication requirements](https://developers.openai.com/plugins/build/auth) and [personal plugins](https://help.openai.com/en/articles/20001256-plugins-in-chatgpt).

1. Choose an HTTPS origin you control. Set `COACH_PUBLIC_ORIGIN` to that exact origin with no path, e.g. `https://chronicle.example.invalid` with your real host substituted. Recreate the API with the updated environment. Leaving this value blank disables the web endpoints.
2. Use your existing ingress. The [Caddy example](../deploy/dockge/Caddyfile.example) assumes Caddy runs on the Docker host. Adjust its upstream if it runs elsewhere. Forward only the exact allowlisted routes. Preserve the external Host, replace forwarded protocol headers at the trusted proxy, enforce TLS, restrict request rate and avoid logging query strings, credentials, authorization headers or bodies. Keep port 1609 restricted to the trusted LAN/proxy. Never publish the whole app, `/agent-control`, `/setup`, `/control`, `/plan` or the state directory. Configure equivalent protections for another ingress. [Caddy proxy reference](https://caddyserver.com/docs/caddyfile/directives/reverse_proxy)
3. Verify that `/.well-known/oauth-protected-resource/mcp` and `/.well-known/oauth-authorization-server` return the exact HTTPS resource and issuer. An unauthenticated POST to `/mcp` must return 401. The external origin must return 404 for `/setup`, `/ready` and `/agent-control/coach/query`. Stop if any private route is accessible.
4. In ChatGPT web open Plugins and add a custom MCP server for `https://YOUR-HOST/mcp`. Choose OAuth with dynamic client registration, or the provided public client `chronicle-chatgpt` with token endpoint authentication `none` if available. Chronicle handles authorization code and S256 PKCE itself. No separate provider is involved. The callback is exactly `https://chatgpt.com/connector_platform_oauth_redirect`. If the UI requests a different callback, inspect the issuer and metadata before proceeding. Do not add wildcard redirects.
5. Sign in only on your own Chronicle HTTPS consent page. For read access use the Chronicle agent read key there. Never give it to ChatGPT or include it in a skill. Confirm that `chronicle_query`, `chronicle_status` and `chronicle_preview` are visible. A preview creates a draft only. Test a recent run and a coverage query in a new chat.
6. Package the [skill](../ai/chronicle-api/skills/chronicle-api/SKILL.md) with `python scripts/package_coach.py /private/Chronicle-skill.zip` from a checkout. Upload the personal plugin ZIP where your account permits, and enable the private Chronicle server alongside it. Alternatively add the skill instructions and reference file to the personal plugin in the editor. For clients accepting a portable server declaration, add `--origin https://YOUR-HOST` to create an endpoint-specific ZIP. Authorize the server separately. Use a new ZIP path each time. [Plugin packaging](https://developers.openai.com/plugins/build/plugins)
7. To allow saving, set `COACH_MCP_WRITES=true` with distinct read and write keys of at least 32 characters. Recreate the API, refresh the connection and reauthorize for `chronicle.read chronicle.write`. Review the write notice before entering the write key on Chronicle. `chronicle_apply` should appear. `chronicle_garmin` also needs both Garmin flags. Test preview, decline, save and separate send decisions. A client confirmation is an owner workflow step. A caller possessing write scope can submit the confirmation field, so grant it only to a trusted private client.
8. Disconnect in ChatGPT and rotate the relevant Chronicle key to invalidate its access and refresh grants. Disable web access by clearing the origin and removing the ingress route. Access grants last 30 minutes and rotating refresh grants last 30 days. Protect the state directory and backup accordingly.

## Roll back

For an immediate feature shutdown, disable Coach, remove the public route, stop optional Drive and recreate the existing services. For a full rollback, stop all writers, preserve failed state privately and restore the compatible backup. Do not use `down -v`. A local rollback cannot undo a remote Garmin schedule, Strava update or other external side effect. Reconcile those before allowing another send.

Use the private backup directory recorded earlier. Replace each digest placeholder with the corresponding previous value from its `.digests` file. Confirm the current directory is still the original stack directory. This example assumes ordinary bind directories and a single Compose file.

```bash
set -eu
umask 077
backup='/absolute/path/to/recorded/backup'
sha256sum -c "$backup/stack.sha256"
old_worker='seanap/chronicle@sha256:PREVIOUS_WORKER_DIGEST'
old_api='seanap/chronicle@sha256:PREVIOUS_API_DIGEST'
docker image inspect "$old_worker" "$old_api" > /dev/null
docker compose stop
mkdir "$backup/failed"
mv data compose.yaml .env "$backup/failed/"
tar -xpf "$backup/stack.tar"
printf 'services:\n  chronicle-worker:\n    image: %s\n  chronicle-api:\n    image: %s\n' \
  "$old_worker" "$old_api" > "$backup/rollback.yaml"
docker compose -f compose.yaml -f "$backup/rollback.yaml" config --quiet
docker compose -f compose.yaml -f "$backup/rollback.yaml" up -d --no-build --pull never
for service in chronicle-worker chronicle-api
do
    cid=$(docker compose ps -q "$service")
    test "$(docker inspect --format '{{.Image}}' "$cid")" = "$(cat "$backup/$service.image")"
    docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' "$cid"
done
```

Keep the same previous digest pins in Dockge before its next action so an update cannot silently pull the failed release again. Verify worker heartbeat, LAN `/ready`, original dashboard and Plan. Restore any separately backed up mounts only with their writers stopped. Preserve failed data for manual reconciliation. After rollback, avoid replaying newly created sessions or approval queues from the failed installation.
