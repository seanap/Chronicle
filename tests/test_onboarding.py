"""Only local temporary state and provider doubles. No real credentials or activity data."""

import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from queue import Queue
from unittest.mock import patch

from chronicle import api_server,config,onboarding
from chronicle.activity_pipeline import _get_garmin_client
from chronicle.agent_runner import agent_provider_status
from chronicle.storage import get_runtime_value, set_runtime_value


class Onboarding(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root=Path(temp.name)
        env=dict(CHRONICLE_MANAGED="true",STATE_DIR=str(self.root),
            SETUP_ENV_FILE=str(self.root/"operator.env"), ENABLE_COACH="true",
            ENABLE_GARMIN="false",ENABLE_WEATHER="false",ENABLE_INTERVALS="false",
            ENABLE_SMASHRUN="false",ENABLE_CRONO_API="false")
        self.enterContext(patch.dict(os.environ,env,clear=True))
        self.settings=config.Settings.from_env()
        self.settings.ensure_state_paths()
        self.enterContext(patch.object(api_server,"settings",self.settings))
        self.client=api_server.app.test_client()

    def save(self,**values):
        return self.client.put("/setup/api/config",json={"values":values})

    def status(self):
        res=self.client.get("/setup/api/status")
        self.assertEqual(res.status_code,200)
        self.assertEqual(res.headers["Cache-Control"],"no-store")
        return res.get_json()

    def test_sources_are_optional_persistent_and_secret_free(self):
        self.assertEqual(set(self.status()["sources"].values()),{"off"})
        secret="synthetic-private-value"
        values=dict(ENABLE_GARMIN=True,GARMIN_EMAIL="user@example.invalid",GARMIN_PASSWORD=secret,
            ENABLE_INTERVALS=True,INTERVALS_USER_ID="fake-account",INTERVALS_API_KEY=secret,
            ENABLE_WEATHER=True,WEATHER_API_KEY=secret,ENABLE_SMASHRUN=True,SMASHRUN_ACCESS_TOKEN=secret,
            ENABLE_CRONO_API=True,CRONO_API_BASE_URL="https://example.invalid",CRONO_API_KEY=secret,
            STRAVA_CLIENT_ID="1234567",STRAVA_CLIENT_SECRET=secret,TIMEZONE="America/Chicago")
        reply=self.save(**values)
        self.assertEqual(reply.status_code,200)
        self.assertNotIn(secret,reply.get_data(as_text=True))
        self.assertTrue(reply.get_json()["secret_presence"]["GARMIN_PASSWORD"])
        self.save(GARMIN_PASSWORD="")
        with patch.object(config,"PROCESS_STARTED_UTC",datetime.now(timezone.utc)+timedelta(days=1)):
            current=config.Settings.from_env()
            self.assertEqual(current.timezone,"America/Chicago")
            self.assertTrue(current.enable_garmin)
            self.assertEqual(current.garmin_password,secret)
            self.assertFalse(current.has_strava)
            self.assertFalse((self.root/"operator.env").exists())
        status=self.status()
        self.assertTrue(status["restart_required"])
        self.assertEqual(status["sources"]["garmin"],"authorize")
        self.assertEqual(status["sources"]["strava"],"authorize")
        self.assertEqual(status["sources"]["crono"],"configured")
        for value in [secret,"1234567","example.invalid","fake-account"]:
            self.assertNotIn(value,str(status))
            self.assertNotIn(value,self.client.get("/setup/api/env").get_data(as_text=True))

    def test_boundary_and_input_errors(self):
        for headers in [{"Host":"untrusted.invalid"},{"Origin":"https://untrusted.invalid"},{"Sec-Fetch-Site":"cross-site"}]:
            r=self.client.put("/setup/api/config",json={"TIMEZONE":"UTC"},headers=headers)
            self.assertEqual(r.status_code,403)
        for path in ["/agent-control/handshake","/editor/assistant/status","/agent/tasks/plan-next-week"]:
            self.assertEqual(self.client.get(path).status_code,404)
        for body in [dict(TIMEZONE="Bad/Zone"),dict(WEATHER_API_KEY="value\nOTHER=bad"),
                     dict(ENABLE_WEATHER=["true"]),dict(CRONO_API_BASE_URL="https://user:password@example.invalid/")]:
            self.assertEqual(self.save(**body).status_code,400)
        self.assertFalse((self.root/"setup_overrides.json").exists())
        self.assertEqual(self.client.post("/setup/api/verify/unknown").status_code,404)
        self.assertEqual(self.client.post("/setup/api/verify/weather").status_code,409)

    def test_provider_check_cannot_return_raw_failures(self):
        self.save(ENABLE_WEATHER=True,WEATHER_API_KEY="test-only-key")
        with patch.object(onboarding,"_probe",side_effect=RuntimeError("test-only-key")):
            res=self.client.post("/setup/api/verify/weather")
            self.assertEqual(res.get_json(),{"state":"unavailable"})
        self.assertEqual(self.status()["sources"]["weather"],"unavailable")
        with patch.object(onboarding,"_probe"):
            self.assertEqual(self.client.post("/setup/api/verify/weather").get_json(),{"state":"verified"})
        self.assertEqual(self.status()["sources"]["weather"],"verified")
        self.save(WEATHER_API_KEY="replacement")
        self.assertEqual(self.status()["sources"]["weather"],"configured")

    def test_oauth_redirect_state_ttl_and_disconnect(self):
        self.save(STRAVA_CLIENT_ID="123",STRAVA_CLIENT_SECRET="test-secret")
        start="/setup/api/strava/oauth/start"
        self.assertEqual(self.client.post(start,json={"redirect_uri":"https://example.invalid/"}).status_code,400)
        result=self.client.post(start,json={}).get_json()
        self.assertEqual(result["redirect_uri"],"http://localhost/setup/strava/callback")
        token=result["state"]
        callback="/setup/strava/callback?code=synthetic&state="
        path=self.settings.processed_log_file
        key=api_server.STRAVA_OAUTH_RUNTIME_KEY
        with patch.object(api_server.requests,"post") as exchange:
            r=self.client.get(callback+"invalid")
            self.assertIn("state_mismatch",r.location)
            record=get_runtime_value(path,key)
            record["created_at_utc"]=(datetime.now(timezone.utc)-timedelta(hours=1)).isoformat()
            set_runtime_value(path,key,record)
            self.assertIn("expired",self.client.get(callback+token).location)
            exchange.assert_not_called()
            token=self.client.post(start,json={}).get_json()["state"]
            exchange.return_value.json.return_value=dict(refresh_token="synthetic-refresh",access_token="synthetic-access")
            response=self.client.get(callback+token)
            self.assertIn("connected",response.location)
            self.assertNotIn("synthetic",response.location)
            self.assertEqual(self.status()["sources"]["strava"],"verified")
            self.assertIn("state_mismatch",self.client.get(callback+token).location)
            exchange.assert_called_once()
            self.assertEqual(self.client.post("/setup/api/strava/disconnect").status_code,200)
            self.assertFalse(config.Settings.from_env().has_strava)
            self.assertFalse(self.settings.strava_token_file.exists())

    def test_garmin_background_never_retries_a_password_login(self):
        self.save(ENABLE_GARMIN=True,GARMIN_EMAIL="user@example.invalid",GARMIN_PASSWORD="not-real")
        current=config.Settings.from_env()
        with patch("garminconnect.Garmin") as signer:
            self.assertIsNone(_get_garmin_client(current))
            signer.assert_not_called()
            cache=self.root/"garmin_tokens"
            cache.mkdir()
            (cache/"garmin_tokens.json").write_text("{}")
            self.assertIsNotNone(_get_garmin_client(current))
            signer.assert_called_once_with()
            self.assertEqual(self.save(GARMIN_EMAIL="other@example.invalid").status_code,409)

    def test_mfa_survives_status_poll_and_can_only_be_consumed_once(self):
        self.save(ENABLE_GARMIN=True,GARMIN_EMAIL="user@example.invalid",GARMIN_PASSWORD="not-real")
        path="/setup/api/garmin/mfa"
        self.assertEqual(self.client.post(path,json={"code":"123456"}).status_code,409)
        challenge={"waiting":True,"code":Queue(1)}
        with patch.object(onboarding,"_challenge",challenge):
            self.assertEqual(self.status()["sources"]["garmin"],"mfa")
            self.assertEqual(self.client.post(path,json={"code":"bad"}).status_code,400)
            res=self.client.post(path,json={"code":"123456"})
            self.assertEqual(res.status_code,202)
            self.assertNotIn("123456",res.get_data(as_text=True))
            self.assertEqual(self.status()["sources"]["garmin"],"checking")
            self.assertEqual(self.client.post(path,json={"code":"123456"}).status_code,409)
            self.assertEqual(challenge["code"].get_nowait(),"123456")
        self.assertNotIn("123456",(self.root/"setup_overrides.json").read_text())

    def test_path_alone_cannot_enable_embedded_codex(self):
        with patch("chronicle.agent_runner.shutil.which",return_value="/unused"):
            self.assertFalse(self.settings.enable_editor_ai)
            self.assertFalse(agent_provider_status(self.settings)["available"])
