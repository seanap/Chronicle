"""In-process owner consent, code exchange and MCP tools. No live credentials."""

import base64
import datetime as dt
import hashlib
import json
import os
import re
import tempfile
import unittest
from contextlib import closing
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlencode, urlsplit

from garminconnect import Garmin

from chronicle.api_server import app
from chronicle.coach_actions import process_pending
from chronicle.config import Settings
from coach_service.mcp import MODERN, PREFIX
from coach_service.store import db, scan
from coach_service.web_auth import CALLBACK, READ, WRITE
from tests.coach_support import fit

ORIGIN = "https://chronicle.example.invalid"
VERIFIER = "test-proof-key-" + "v" * 32
READ_KEY = "r" * 40
WRITE_KEY = "w" * 40


class OwnerConsent(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        env = patch.dict(
            os.environ,
            STATE_DIR=temp.name,
            ENABLE_AGENT_CONTROL_API="true",
            ENABLE_COACH="true",
            COACH_PUBLIC_ORIGIN=ORIGIN,
            AGENT_CONTROL_READ_API_KEY=READ_KEY,
            AGENT_CONTROL_WRITE_API_KEY=WRITE_KEY,
            COACH_MCP_WRITES="false",
            ENABLE_COACH_GARMIN_SYNC="true",
            ENABLE_GARMIN="true",
        )
        env.start()
        self.addCleanup(env.stop)
        self.client = app.test_client()
        self.client_id = "chronicle-chatgpt"
        self.args = {
            "client_id": self.client_id,
            "redirect_uri": CALLBACK,
            "resource": ORIGIN + "/mcp",
            "code_challenge_method": "S256",
            "code_challenge": base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest())
            .decode()
            .rstrip("="),
            "response_type": "code",
            "scope": READ,
            "state": "fixture-state",
        }

    def post(self, url, **kwargs):
        return self.client.post(url, base_url=ORIGIN, **kwargs)

    def code(self, key=READ_KEY):
        path = "/oauth/authorize?" + urlencode(self.args)
        result = self.client.get(path, base_url=ORIGIN)
        self.assertEqual(result.status_code, 200, result.data)
        self.assertIn("no-store", result.headers["Cache-Control"])
        self.assertNotIn(key, result.get_data(as_text=True))
        csrf = re.search('name="csrf" value="(.*?)"', result.get_data(as_text=True)).group(1)
        res = self.post(
            path, data={"csrf": csrf, "key": key, "decision": "allow"}, headers={"Origin": ORIGIN}
        )
        self.assertEqual(res.status_code, 302, res.data)
        self.assertTrue(res.location.startswith(CALLBACK + "?"))
        params = parse_qs(urlsplit(res.location).query)
        self.assertEqual(params["state"], ["fixture-state"])
        self.assertEqual(params["iss"], [ORIGIN])
        return params["code"][0]

    def exchange(self, code, **updates):
        return self.post(
            "/oauth/token",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "code_verifier": VERIFIER,
                "client_id": self.args["client_id"],
                "redirect_uri": CALLBACK,
                "resource": ORIGIN + "/mcp",
                **updates,
            },
        )

    def mcp(self, token, method="tools/list", params=None, headers=None):
        return self.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
            headers={"Authorization": "Bearer " + token, **(headers or {})},
        )

    def test_read_only_discovery_rotation_and_revocation(self):
        for url in (
            "/.well-known/oauth-protected-resource/mcp",
            "/.well-known/oauth-authorization-server",
        ):
            doc = self.client.get(url, base_url=ORIGIN).get_json()
            self.assertEqual(doc["scopes_supported"], [READ])
        response = self.mcp(READ_KEY)
        self.assertEqual(response.status_code, 401)
        self.assertIn("resource_metadata", response.headers["WWW-Authenticate"])
        code = self.code()
        res = self.exchange(code)
        self.assertEqual(res.status_code, 200, res.data)
        data = res.get_json()
        self.assertEqual(self.exchange(code).status_code, 400)
        token = data["access_token"]
        result = self.mcp(token, "initialize", {"protocolVersion": "2025-11-25"}).get_json()
        self.assertEqual(result["result"]["protocolVersion"], "2025-11-25")
        names = [t["name"] for t in self.mcp(token).get_json()["result"]["tools"]]
        self.assertCountEqual(names, ["chronicle_query", "chronicle_status", "chronicle_preview"])
        self.assertIn("error", self.mcp(token, "tools/call", {"name": "chronicle_apply"}).get_json())
        result = self.mcp(
            token, "tools/call", {"name": "chronicle_query", "arguments": {"op": "capabilities"}}
        )
        self.assertFalse(result.get_json()["result"]["isError"])
        self.assertEqual(self.mcp(token, headers={"Origin": "https://denied.invalid"}).status_code, 403)
        refresh = {
            "client_id": self.client_id,
            "resource": ORIGIN + "/mcp",
            "grant_type": "refresh_token",
            "refresh_token": data["refresh_token"],
        }
        next_token = self.post("/oauth/token", data=refresh)
        self.assertEqual(next_token.status_code, 200, next_token.data)
        self.assertNotEqual(data["refresh_token"], next_token.get_json()["refresh_token"])
        self.assertEqual(self.post("/oauth/token", data=refresh).status_code, 400)
        with patch.dict(os.environ, AGENT_CONTROL_READ_API_KEY="q" * 40):
            self.assertEqual(self.mcp(next_token.get_json()["access_token"]).status_code, 401)

    def test_proof_resource_callback_and_csrf_required(self):
        for update in (
            {"scope": READ + " " + WRITE},
            {"code_challenge_method": "plain"},
            {"resource": ORIGIN},
            {"redirect_uri": "https://denied.invalid"},
            {"client_id": "unknown"},
        ):
            path = "/oauth/authorize?" + urlencode({**self.args, **update})
            res = self.client.get(path, base_url=ORIGIN)
            self.assertEqual(res.status_code, 400, res.data)
        res = self.post(
            "/oauth/authorize?" + urlencode(self.args), data={"key": READ_KEY, "decision": "allow"}
        )
        self.assertEqual(res.status_code, 403)
        code = self.code()
        self.assertEqual(self.exchange(code, resource=ORIGIN).status_code, 400)
        self.assertEqual(self.exchange(code, code_verifier="z" * 50).status_code, 400)
        self.assertEqual(self.exchange(code, redirect_uri=ORIGIN).status_code, 400)

    def test_expiry(self):
        result = self.exchange(self.code()).get_json()
        with patch("coach_service.web_auth.time.time", return_value=4_000_000_000):
            self.assertEqual(self.mcp(result["access_token"]).status_code, 401)

    def test_disabled_and_no_off_origin_discovery(self):
        url = "/.well-known/oauth-authorization-server"
        self.assertEqual(self.client.get(url).status_code, 403)
        with patch.dict(os.environ, COACH_PUBLIC_ORIGIN=""):
            self.assertEqual(self.client.get(url, base_url=ORIGIN).status_code, 404)

    def test_registered_write_client_modern_discovery_and_tool_controls(self):
        with patch.dict(os.environ, COACH_MCP_WRITES="true"):
            self.assertEqual(
                self.post(
                    "/oauth/register", json={"redirect_uris": ["https://not-allowed.invalid"]}
                ).status_code,
                400,
            )
            client = self.post(
                "/oauth/register",
                json={"redirect_uris": [CALLBACK], "token_endpoint_auth_method": "none"},
            )
            self.assertEqual(client.status_code, 201)
            self.args.update(scope=READ + " " + WRITE, client_id=client.get_json()["client_id"])
            token = self.exchange(self.code(WRITE_KEY)).get_json()["access_token"]
            listed = self.mcp(token).get_json()["result"]["tools"]
            self.assertEqual(len(listed), 5)
            for tool in listed:
                if tool["name"] in ("chronicle_apply", "chronicle_garmin"):
                    self.assertTrue(tool["annotations"]["destructiveHint"])
                    self.assertIn("confirmed", tool["inputSchema"]["required"])
            meta = {
                PREFIX + "protocolVersion": MODERN,
                PREFIX + "clientInfo": {"name": "fixture", "version": "1"},
                PREFIX + "clientCapabilities": {},
            }
            headers = {"MCP-Protocol-Version": MODERN, "Mcp-Method": "server/discover"}
            result = self.mcp(token, "server/discover", {"_meta": meta}, headers=headers).get_json()
            self.assertIn(MODERN, result["result"]["supportedVersions"])
            self.assertEqual(
                self.mcp(token, "tools/list", {"_meta": meta}, headers=headers).status_code, 400
            )
            with patch.dict(os.environ, COACH_MCP_WRITES="false"):
                self.assertEqual(self.mcp(token).status_code, 401)

    def test_chat_round_trip_with_real_sdk_and_simulated_remote_calendar(self):
        settings = Settings.from_env()
        inbox = settings.state_dir / "coach" / "inbox"
        inbox.mkdir(parents=True)
        (inbox / "run.fit").write_bytes(fit(repeats=(10, 80, 150, 220, 290), gps=True))
        with closing(db(inbox.parent / "coach.db")) as c:
            scan(c, inbox)
        with patch.dict(os.environ, COACH_MCP_WRITES="true"):
            self.assertIn(READ + " " + WRITE, self.mcp("absent").headers["WWW-Authenticate"])
            self.args["scope"] = READ + " " + WRITE
            token = self.exchange(self.code(WRITE_KEY)).get_json()["access_token"]

            def call(tool, args, error=False):
                response = self.mcp(
                    token, "tools/call", {"name": "chronicle_" + tool, "arguments": args}
                )
                self.assertLessEqual(len(response.data), 8192)
                result = response.get_json()["result"]
                self.assertEqual(result["isError"], error, result)
                return json.loads(result["content"][0]["text"])

            recent = call("query", {"op": "recent"})["data"][0]
            self.assertEqual(
                call("query", {"op": "window", "id": recent["id"]})["data"]["result"]["W"], 300
            )
            hills = call("query", {"op": "hills", "id": recent["id"]})["data"]["result"]
            self.assertEqual(len(hills["reps"]), 5)
            day = str(dt.date.today() + dt.timedelta(days=3))
            draft = call(
                "preview",
                {
                    "date_local": day,
                    "planned_miles": 4,
                    "workout": {
                        "label": "Steady",
                        "steps": [{"type": "run", "duration": "4mi", "target": "H(z2)"}],
                    },
                },
            )
            ack = {k: draft[k] for k in ("draft_id", "version")}
            status = {"draft_id": draft["draft_id"]}
            call("apply", ack, error=True)
            self.assertEqual(call("query", {"op": "plan", "date": day})["data"]["days"], [])
            ack["confirmed"] = True
            self.assertEqual(call("apply", ack)["status"], "applied")
            self.assertEqual(call("apply", ack)["status"], "applied")
            plan = call("query", {"op": "plan", "date": day})["data"]["days"]
            self.assertEqual(len(plan[0]["sessions"]), 1)
            self.assertEqual(call("status", status)["garmin"], "not_requested")
            call("garmin", {**ack, "confirmed": False}, error=True)
            self.assertEqual(call("garmin", ack)["garmin"], "queued")
            sdk = Garmin()
            sdk.client = Mock()
            sdk.client.post.side_effect = [{"workoutId": 8042}, {"ok": True}]
            sdk.connectapi = Mock(return_value={"calendarItems": [{"date": day, "workoutId": 8042}]})
            for _ in range(2):
                process_pending(settings, lambda: sdk)
            self.assertEqual(call("status", status)["garmin"], "verified")
            self.assertEqual(sdk.client.post.call_count, 2)
            self.assertEqual(sdk.client.post.call_args.kwargs["json"], {"date": day})
            self.assertTrue(sdk.client.post.call_args.args[1].endswith("/8042"))
            self.assertEqual(sdk.connectapi.call_count, 1)
