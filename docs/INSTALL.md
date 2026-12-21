# Install Chronicle with Codex

Ask Codex to install https://github.com/seanap/Chronicle and configure Garmin and ChatGPT. Use your own account and computer. [Agent instructions](../AGENTS.md) guide the process. Each person needs their own installation.

## Prepare the host

Use Python 3.12 and a local Linux Docker engine 28+ with Compose v2 or newer. Use existing tools when available. If missing, have Codex obtain [Python](https://www.python.org/downloads/) and the appropriate Docker package with permission. On [Mac](https://docs.docker.com/desktop/setup/install/mac-install/) choose the Apple Silicon or Intel build. On [Windows 11](https://docs.docker.com/desktop/setup/install/windows-install/) use Linux containers and updated WSL 2 with virtualization enabled. Start Docker Desktop and enable login startup if desired. Desktop must stay awake and Docker running. On [Linux](https://docs.docker.com/engine/install/) use the distribution-specific Engine and Compose plugin instructions, enable service startup and use the local socket. Docker administration is privileged. Never forward it to SentinelX.

## Guided setup

Clone the repository and run these commands from its root. On Windows substitute `py -3` for `python3`. Inspect doctor first. If external, use [Dockge instructions](COACH_DEPLOYMENT.md) instead. Substitute your IANA timezone. Use --yes for authorized changes only.

```sh
python3 -I scripts/chronicle_ctl.py doctor
python3 -I scripts/chronicle_ctl.py install --sources garmin --timezone America/New_York --yes
python3 -I scripts/chronicle_ctl.py sources --open --wait 300
python3 -I scripts/chronicle_ctl.py resume --yes
python3 -I scripts/chronicle_ctl.py verify
```

Use the local browser to save and sign in, including MFA. Never type secrets into chat. Garmin suffices for Coach. Add any of strava, intervals, weather, smashrun, crono as comma-separated choices. Use Show all sources to change this later. Strava needs a registered application with localhost callback and Connect Strava OAuth. Other optional sources use their account settings linked in Sources. Uncheck unwanted sources and save, then resume. Revoke credentials at the provider. Private application state lives in Docker volumes. Keep the local account and Docker engine trusted. Use an SSH loopback forward for the printed port on a headless server.

Install pulls the published Chronicle image and pins its digest for both roles. If incompatible_image appears, wait for the multiarchitecture release before retrying. Do not replace a working stack. Use status to inspect pending sources, worker health and indexing. A configured source may need a fresh check. An empty index can mean import is still underway.

## ChatGPT

With consent run `connect --yes` using the same command prefix. This starts enrollment of a dedicated restricted SentinelX agent. Chronicle packages the upstream Linux client so its Unix socket stays inside the Linux engine even on Docker Desktop. This packaging still needs real desktop and enrollment trials. On a headless server add --headless and forward the displayed port on localhost to the same server port over SSH. Finish sign-in privately. Repeat verify. Connect the SentinelX app in ChatGPT and use the enrolled host in [the chat instructions](COACH_SENTINELX.md). Only follow the native Linux service instructions there for existing external installations.

Default access is read-only. With separate consent use `access --access plan --yes` or `access --access deliver --yes` after checking Garmin. Use `access --access read --yes` to narrow it. Preview and approve the exact workout before saving and independently authorize delivery. A caller flag is a claim, not proof. Strava edits require `access --descriptions on --yes` and reconnecting Strava. Use `disconnect --yes` and revoke the host in SentinelX to end remote access.

## Maintenance

Use `status`, `verify` and `diagnostics` for inspection. Use `resume --yes` after interruption or saved settings, `repair --yes` to recreate roles or add --port for conflicts. Keep the installation directory private under ~/Library/Application Support/Chronicle on Mac, %LOCALAPPDATA%/Chronicle on Windows or ~/.local/share/chronicle on Linux. Keep its records with the associated Docker volumes.

`backup --yes` briefly stops services and writes a private unencrypted archive with credentials in backups. Copy the entire backup directory to encrypted storage. `update --yes` takes a cold copy and tests the replacement before switching. `rollback --yes` returns to the prior data generation. `restore --backup ID --yes` accepts an ID or absolute trusted backup directory and verifies checksums and SQLite in a fresh volume. Reconcile changes since the snapshot before reauthorizing writes or remote access. `uninstall --yes` retains private volumes and backups. Resume can restart it. Never prune volumes as a repair.
