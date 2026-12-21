# Chronicle for coding agents

Chronicle is a private, single-athlete training application. The API and worker share persistent state. Coach does the analysis locally. Codex can set up and maintain the app. ChatGPT can use the optional SentinelX connection. None of these roles requires an embedded assistant, a model key or the old companion.

## When asked to install, diagnose or maintain

1. Read [the installation skill](.agents/skills/chronicle-install/SKILL.md) and [the runbook](docs/INSTALL.md). Work on the requested host and inspect it before changing anything. A request to inspect is read-only.
2. From this checkout run `python3 -I scripts/chronicle_ctl.py doctor` on macOS or Linux, or `py -3 -I scripts/chronicle_ctl.py doctor` on Windows. If absent, follow the runbook's host prerequisites. Use the JSON result to decide the next step. A missing dependency is actionable even when the command exits 2.
3. Reuse the detected project. Never adopt, replace, stop or auto-update an existing Docker or Dockge installation. Use [the operator guide](docs/COACH_DEPLOYMENT.md) for external stacks. For a managed project inspect `status` and `resume` it. Use published releases for ordinary users. Do not build from a development branch as an installation fallback.
4. Ask only for needed choices, elevation, authentication and meaningful changes to trust or data. Pass `--yes` only for authorized operations. Use [Sources](docs/SOURCES_SETUP.md) and the local enrollment browser for secrets. Never inspect populated forms, .env, tokens, provider responses, agent identities, route data, raw logs or backup contents in chat. Use `diagnostics` for shareable status.
5. Verify each requested layer. Separate service health, source authorization, indexed activity, the local handler, actual ChatGPT access, a Garmin calendar entry and watch sync. Report pending and untested steps explicitly. See [verification](docs/INSTALL_VERIFICATION.md).

## When asked to contribute

Read [CONTRIBUTING.md](CONTRIBUTING.md) and [the architecture](docs/AGENT_ARCHITECTURE.md). Use an isolated branch and synthetic fixtures. Check the working tree first and preserve unrelated edits. Keep all analysis and authorization in Chronicle and the transport narrow. Run focused tests and the regression suite. Never publish, merge, enroll a host, create an external workout or disclose an issue without authorization. Never use a live data directory as a test fixture.
