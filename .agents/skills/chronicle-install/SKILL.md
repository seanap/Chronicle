---
name: chronicle-install
description: Install, onboard, inspect, troubleshoot, back up, restore, update, roll back or uninstall Chronicle. Use for local Docker systems, Dockge, source sign-in and Chronicle Coach access from ChatGPT through SentinelX.
---

# Operate Chronicle

Resolve the repo root three directories above this file. Read [INSTALL.md](../../../docs/INSTALL.md). Run the steps yourself, keeping the user in control of account sign-ins, host permissions and write access.

- Detect the OS and an existing installation before any change. Run `python3 -I scripts/chronicle_ctl.py doctor` from the checkout, or `py -3 -I scripts/chronicle_ctl.py doctor` in Windows PowerShell. If required install the supported prerequisites with permission, then retry. Parse the JSON even for nonzero exits. Do not request logs or arbitrary environment dumps.
- For `external` use [the Dockge runbook](../../../docs/COACH_DEPLOYMENT.md). Reuse existing credentials, Linux service and socket. For `managed` inspect `status`. For `interrupted` or a pending recovery use `resume --yes` with the existing authorization. For `new` choose only requested sources, the local IANA time zone and an available loopback port. Execute the authorized install once. Use no optional AI runtime or companion.
- Use `sources --open --wait 300` to present [the relevant integrations](../../../docs/SOURCES_SETUP.md). Have the owner enter values and MFA in the local browser. If interrupted, use `status` and reopen Sources. Do not read the filled page. Apply pending settings with `resume --yes`. Allow an optional service to remain pending.
- For ChatGPT access explain what leaves the device. Connect only on request. Deliver the [new chat check](../../../docs/COACH_SENTINELX.md) and verify the read path first. Keep planning, device delivery and Strava writes off unless explicitly authorized. Never infer consent from a client-supplied flag.
- For maintenance follow the operation table and backup procedure in the runbook. Respect the scope of existing permission. Prefer the smallest repair. Preserve private state and credentials on removal. Never remove a volume to fix a failed start.
- Finish with `verify` and [the acceptance checks](../../../docs/INSTALL_VERIFICATION.md). Distinguish what was observed locally from real upstream, ChatGPT and watch results. For a bug export `diagnostics`, review it and follow [CONTRIBUTING.md](../../../CONTRIBUTING.md).
