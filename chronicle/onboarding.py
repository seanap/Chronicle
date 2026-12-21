"""Minimal, non-secret setup signals shared by the local UI and installer.

No network I/O in status. Explicit tests reuse Chronicle's clients and provider
contracts. The one-process managed API keeps an MFA challenge only in memory.
"""

from __future__ import annotations

import os
import re
import sqlite3
import threading
import time
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from functools import wraps
from queue import Queue
from urllib.parse import quote, urlsplit

import requests
from flask import Blueprint, request

from .config import PROCESS_STARTED_UTC, Settings
from .setup_config import PROVIDER_FIELDS, read_setup_overrides_payload
from .storage import get_runtime_value, is_worker_healthy, set_runtime_value

web = Blueprint("onboarding", __name__, url_prefix="/setup/api")
PROVIDERS = frozenset(PROVIDER_FIELDS) - {"general"}
CHECKS = {"verified", "unavailable", "reauthorize", "rate_limited"}
_lock = threading.Lock()
_updates = threading.RLock()
_challenge = None


def managed():
    return os.getenv("CHRONICLE_MANAGED") == "true"


def serialized(func):
    """Serialize credential changes, OAuth state consumption and token updates."""
    @wraps(func)
    def locked(*args, **kwargs):
        with _updates:
            return func(*args, **kwargs)
    return locked


def garmin_busy():
    with _lock:
        return _challenge is not None


def crono_url(value):
    try:
        u = urlsplit(value)
        return (u.scheme in {"http","https"} and bool(u.hostname) and u.username is None
                and u.password is None and not u.query and not u.fragment
                and "\\" not in value and not any(c.isspace() for c in value)
                and (u.port is None or 0 < u.port <= 65535))
    except (TypeError, ValueError):
        return False


def boundary():
    """Reject cross-site browser requests and rebinding to the managed local API."""
    if managed():
        if not re.fullmatch(r"(?:localhost|127\.0\.0\.1|\[::1\])(?::\d{1,5})?", request.host.lower()):
            return {"error": "Use the local Chronicle address."}, 403
        if request.path.startswith(("/agent-control/", "/agent/", "/editor/assistant/")):
            return {"error": "Disabled in managed installations"}, 404
    if managed() or request.path.startswith("/setup/api/"):
        origin = request.headers.get("Origin")
        if request.method not in {"HEAD", "GET", "OPTIONS"} and (
            request.headers.get("Sec-Fetch-Site") == "cross-site"
            or (origin and origin != request.host_url.rstrip("/"))
        ):
            return {"error": "Use the Sources page on the same origin."}, 403


def _configured(s, provider):
    if provider == "strava":
        if not s.strava_client_id or not s.strava_client_secret:
            return "missing" if s.strava_client_id or s.strava_client_secret else "off"
        return "configured" if s.strava_refresh_token else "authorize"
    name = "crono_api" if provider == "crono" else provider
    if not getattr(s, "enable_" + name):
        return "off"
    required = PROVIDER_FIELDS[provider][1:]
    if provider == "crono":
        required = ["CRONO_API_BASE_URL"]
    if not all(getattr(s, k.lower()) for k in required):
        return "missing"
    return "configured"


def _key(provider):
    return "setup.check." + provider


def remember(s, provider, result):
    if provider not in PROVIDERS or result not in CHECKS | {"changed"}:
        raise ValueError("invalid source state")
    set_runtime_value(s.processed_log_file, _key(provider), [result, int(time.time())])


def _verification(s, provider):
    state = _configured(s, provider)
    if state != "configured":
        return state
    if provider == "garmin":
        if _challenge:
            return "mfa" if _challenge["waiting"] else "checking"
        if _blocked(s):
            return "rate_limited"
    record = get_runtime_value(s.processed_log_file, _key(provider), None)
    if isinstance(record, list) and len(record) == 2 and record[0] in CHECKS and isinstance(record[1], int):
        if 0 <= time.time() - record[1] < 86400:
            return record[0]
    if (
        provider == "garmin"
        and managed()
        and not (s.state_dir / "garmin_tokens" / "garmin_tokens.json").is_file()
    ):
        return "authorize"
    return "configured"


def _blocked(s):
    until = get_runtime_value(s.processed_log_file, "garmin.login_blocked_until_utc", "")
    try:
        return datetime.fromisoformat(until) > datetime.now(timezone.utc)
    except (TypeError, ValueError):
        return False


def coach_health(s):
    if not s.enable_coach:
        return "off"
    db = s.state_dir / "coach" / "coach.db"
    if not db.is_file():
        return "starting"
    try:
        with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=0.25)) as c:
            if c.execute("SELECT 1 FROM imports WHERE status IN ('review','quarantine') LIMIT 1").fetchone():
                return "review"
            from coach_service.store import setting

            if int(setting(c, "inventory_error", 0)) > int(setting(c, "inventory_success", 0)):
                return "deferred"
            if time.time() - int(setting(c, "last_scan", 0)) > 300:
                return "stale"
            return "indexed" if c.execute("SELECT 1 FROM runs LIMIT 1").fetchone() else "empty"
    except (sqlite3.Error, ValueError, OSError):
        return "unavailable"


@web.get("/status")
def status():
    s = Settings.from_env()
    updated = read_setup_overrides_payload(s.state_dir).get("updated_at_utc")
    boot = get_runtime_value(s.processed_log_file, "worker.started_at_utc", "")
    # Both timestamps originate in Chronicle and are always UTC.
    changed = bool(updated and (updated > str(boot) or updated > PROCESS_STARTED_UTC.isoformat()))
    return {
        "schema": 1,
        "managed": managed(),
        "sources": {key: _verification(s, key) for key in sorted(PROVIDERS)},
        "restart_required": changed,
        "worker": is_worker_healthy(s.processed_log_file, s.worker_health_max_age_seconds),
        "coach": coach_health(s),
        "descriptions": not managed() or os.getenv("CHRONICLE_STRAVA_WRITES") == "true",
    }


def _garmin(s, challenge):
    from .activity_pipeline import _get_garmin_client

    def prompt():
        challenge["waiting"] = True
        return challenge["code"].get(timeout=180)

    global _challenge
    result = "unavailable"
    try:
        client = _get_garmin_client(s, prompt_mfa=prompt)
        result = "verified" if client is not None else "rate_limited" if _blocked(s) else "reauthorize"
    except Exception:
        result = "unavailable"
    finally:
        try:
            remember(s, "garmin", result)
        finally:
            with _lock:
                _challenge = None


@web.post("/garmin/mfa")
def mfa():
    if not managed():
        return {"error": "Use your existing Garmin session."}, 404
    data = request.get_json(silent=True)
    code = data.get("code") if isinstance(data, dict) else None
    if not isinstance(code, str) or not re.fullmatch(r"[0-9]{4,10}", code):
        return {"error": "Enter the code from Garmin."}, 400
    with _lock:
        if not _challenge or not _challenge["waiting"]:
            return {"error": "Start Garmin sign-in first."}, 409
        _challenge["waiting"] = False
        _challenge["code"].put_nowait(code)
    return {"state": "checking"}, 202


def _probe(s, provider):
    from .stat_modules import crono_api, smashrun
    from .strava_client import StravaClient

    args = {}
    if provider == "strava":
        StravaClient(s).get_recent_activities(per_page=1)
        return
    if provider == "intervals":
        uid = quote(s.intervals_user_id, safe="")
        url = f"https://intervals.icu/api/v1/athlete/{uid}/activities"
        args.update(
            auth=("API_KEY", s.intervals_api_key),
            params={"oldest": str(date.today() - timedelta(days=1)), "newest": str(date.today())},
        )
    elif provider == "weather":
        url = "https://api.weatherapi.com/v1/current.json"
        args["params"] = {"q": "London", "key": s.weather_api_key}
    elif provider == "smashrun":
        url = smashrun.BASE_URL + "/my/stats"
        args["headers"] = smashrun._headers(s.smashrun_access_token)
    elif provider == "crono":
        base = s.crono_api_base_url.rstrip("/")
        if not crono_url(base):
            raise ValueError("invalid Crono address")
        url = base + "/api/v1/summary/today-macros"
        args.update(headers=crono_api._headers(s.crono_api_key), params={"date": str(date.today())})
    else:
        raise ValueError("unknown provider")
    with requests.get(url, **args, allow_redirects=False, timeout=10) as reply:
        reply.raise_for_status()
        if reply.status_code != 200 or not isinstance(reply.json(), (list, dict)):
            raise ValueError("unexpected response")


@web.post("/verify/<provider>")
@serialized
def verify(provider):
    global _challenge
    if provider not in PROVIDERS or not managed():
        return {"error": "Source test unavailable."}, 404
    s = Settings.from_env()
    state = _configured(s, provider)
    if state != "configured":
        return {"state": state}, 409
    if provider == "garmin":
        if _blocked(s):
            return {"state": "rate_limited"}, 429
        with _lock:
            if not _challenge:
                _challenge = {"waiting": False, "code": Queue(maxsize=1)}
                threading.Thread(target=_garmin, args=(s, _challenge), daemon=True).start()
        return {"state": "checking"}, 202
    try:
        _probe(s, provider)
        result = "verified"
    except Exception as error:
        code = getattr(getattr(error, "response", None), "status_code", None)
        result = "reauthorize" if code in (401, 403) else "rate_limited" if code == 429 else "unavailable"
    remember(s, provider, result)
    return {"state": result}
