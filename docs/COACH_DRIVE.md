# Optional outbound Drive transport

Skip this entire page for the Chronicle API or web ChatGPT connection. The worker and API do not start a Drive client. Use this independent service only if an authorized client needs a text mailbox and can replace the contents of existing Drive files by ID.

## Set up once, privately

1. Use a private Google Cloud project with the Drive API enabled. Configure its consent screen and, if in testing mode, add the owning account as a test user. Create a Desktop OAuth client and download its JSON. See [Google's native app guide](https://developers.google.com/identity/protocols/oauth2/native-app) and [file access scopes](https://developers.google.com/workspace/drive/api/guides/api-specific-auth). Only `drive.file` is requested.
2. On a computer with a browser, create a private directory outside the checkout. Put the real download at `client.json` there. Set `COACH_DRIVE_STATE` to the full directory path. From the Chronicle checkout with its Python requirements installed, run `python -m coach_service.bridge setup`. Complete consent in your local browser. It uses a loopback callback.
3. The setup command writes `token.json` and `ids.json` in the private directory. It creates a private folder and five individual text files. Keep them unshared and owned by this account. An interrupted setup can resume using its partial ID list and token. Keep both together. Use `python -m coach_service.bridge reauthorize` with the existing IDs and desktop client to replace expired access. The new token is saved after checking ownership and access.
4. To test locally, set `COACH_INDEX` to the absolute path of an existing Chronicle `coach.db` and run `python -m coach_service.bridge run`. Stop the local poller before moving to the server. Never run two pollers for one mailbox. Preserve the entire mailbox state, including `mailbox.db`, when moving it. Keep the desktop client download on the private setup computer.
5. To run in Dockge later, merge just the service under `services` in [drive.optional.yaml](../deploy/dockge/drive.optional.yaml). Keep the same approved image as the other two services. Create a private `./coach-drive` alongside `./data`. Transfer the token, IDs and existing reply journal securely. Use permissions 0700 on the private directory and 0600 on credentials. Set `COACH_DRIVE_UID` and `COACH_DRIVE_GID` to a user that can read the index and write only that separate state. The default example uses 1000. Check the real mount paths and timezone. Never attach Chronicle's main `.env` or any provider keys to this service.

The service needs only outbound HTTPS and a read-only mount for the index. It has no HTTP port. Check the service health with `python -m coach_service.bridge health`. The heartbeat checks successful polling and access to the index. Check the scan timestamp separately. Omit or stop this service without affecting imports, the API, Plan or Garmin.

## Round-trip acceptance

| Client | Replace bytes in | Read |
|---|---|---|
| Regular web or Android, one outstanding request shared between them | Chronicle Ask.txt | Chronicle Answer.txt |
| Pip, one independent request | Chronicle Pip Ask.txt | Chronicle Pip Answer.txt |
| All readers | No writes | Chronicle Now.txt |

Find the original file IDs privately. Replace the existing request bytes with one UTF-8 JSON object as `text/plain`. Never create another file for a request. Start with `{"rid":"test_web_001","op":"recent","limit":1}`. Use a fresh globally unique 6–48 character ID containing letters, digits, underscores or hyphens. Never place credentials, instructions, private notes or personal identifiers in a request. Only index queries are supported. No uploads, scheduling, approvals or Chronicle application data are exposed through this channel.

Wait up to 25 seconds, reread the existing answer by its ID and check `rid`, `utc`, `expires`, date and activity. Ignore unrelated, expired or stale replies. Retry once with the same ID and identical body. A new request older than five minutes is rejected. Completed replies are retained for seven days. Replays return the original answer. A changed body with the same ID is rejected. Expired IDs are remembered for another 30 days. Use a fresh ID for new data.

Verify separately on web, Android and Pip with distinct IDs. Try both slots concurrently and restart the service with the original journal. Record latency, request and answer sizes, matching IDs and successful restart privately. Test an inaccessible client and confirm the local API still works. Never share the folder to bypass access errors. If a client cannot overwrite files by ID, use the read-only Now brief or the direct Chronicle query interface. An existing signed-in activity page is a separately labeled fallback if the owner chooses to use it.

Now summarizes the last three indexed runs and seven days through today. Check dates, stale indicators and inventory coverage. A read-only brief does not prove the client can write. A fake-session test does not verify live Google permissions or client capabilities.
