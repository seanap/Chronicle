"""Single-owner OAuth adapter for the private ChatGPT MCP client.

OAuthLib handles the authorization-code/PKCE and refresh grants. Only the
Chronicle owner can grant access, using existing agent keys on Chronicle's
origin. Tokens are opaque, resource-bound, scoped, expiring and revocable.
"""

import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import time
from contextlib import closing, contextmanager
from types import SimpleNamespace
from urllib.parse import urlencode, urlsplit

from flask import Blueprint, abort, make_response, render_template, request
from oauthlib.oauth2 import OAuth2Error, RequestValidator, WebApplicationServer

from chronicle.config import Settings

web = Blueprint("coach_web", __name__)
CALLBACK = "https://chatgpt.com/connector_platform_oauth_redirect"
READ = "chronicle.read"
WRITE = "chronicle.write"
COOKIE = "__Host-chronicle-consent"


def _digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def _active(current):
    return (
        current.enable_coach
        and current.enable_agent_control_api
        and bool(os.getenv("COACH_PUBLIC_ORIGIN"))
    )


def config():
    current = Settings.from_env()
    origin = os.getenv("COACH_PUBLIC_ORIGIN", "").rstrip("/")
    if not _active(current):
        abort(404)
    parsed = urlsplit(origin)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.netloc != request.host
        or parsed.username
        or parsed.password
        or parsed.path
        or parsed.query
        or parsed.fragment
        or not (request.is_secure or request.headers.get("X-Forwarded-Proto") == "https")
    ):
        abort(403)
    scopes = [READ]
    if (
        os.getenv("COACH_MCP_WRITES", "").lower() in ("true", "yes", "1")
        and _owner(current, [READ])
        and _owner(current, [READ, WRITE])
        and current.agent_control_read_api_key != current.agent_control_write_api_key
    ):
        scopes.append(WRITE)
    return current, origin, scopes


def _owner(current, scopes):
    # Key rotation also revokes tokens. No keys or OAuth secrets go into metadata.
    key = current.agent_control_write_api_key if WRITE in scopes else current.agent_control_read_api_key
    return key if key and len(key) >= 32 else None


@contextmanager
def _store(current):
    root = current.state_dir / "agent_control"
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    with closing(sqlite3.connect(root / "coach_oauth.db", timeout=3)) as c, c:
        c.execute("""CREATE TABLE IF NOT EXISTS grants(
                     digest TEXT PRIMARY KEY,kind TEXT,data TEXT,expires INTEGER)""")
        c.execute("CREATE INDEX IF NOT EXISTS grants_expires ON grants(expires)")
        c.execute("BEGIN IMMEDIATE")
        c.execute("DELETE FROM grants WHERE expires<=?", (int(time.time()),))
        yield c


def _put(c, kind, secret, data, lifetime):
    c.execute(
        "INSERT INTO grants VALUES(?,?,?,?)",
        (_digest(secret), kind, json.dumps(data), int(time.time()) + lifetime),
    )


def _lookup(c, kind, secret):
    if not secret or not isinstance(secret, str) or len(secret) > 512:
        return None
    row = c.execute(
        "SELECT data FROM grants WHERE kind=? AND digest=? AND expires>?",
        (kind, _digest(secret), int(time.time())),
    ).fetchone()
    return json.loads(row[0]) if row else None


def _bound(current, origin, allowed, entry):
    if not entry or entry.get("resource") != origin + "/mcp" or not set(entry["scopes"]) <= set(allowed):
        return False
    key = _owner(current, entry["scopes"])
    return bool(key and hmac.compare_digest(_digest(key), entry["owner"]))


def authorized(current, origin, allowed):
    scheme, _, token = request.headers.get("Authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not token:
        return None
    with _store(current) as c:
        grant = _lookup(c, "access", token)
        if _bound(current, origin, allowed, grant):
            return grant["scopes"]
    return None


class Validator(RequestValidator):
    def __init__(self, c, current, origin, allowed):
        self.c = c
        self.current = current
        self.origin = origin
        self.allowed = allowed

    def validate_client_id(self, client_id, request, *args, **kwargs):
        if client_id != "chronicle-chatgpt" and not _lookup(self.c, "client", client_id):
            return False
        request.client = SimpleNamespace(client_id=client_id)
        return True

    authenticate_client_id = validate_client_id

    def client_authentication_required(self, request, *args, **kwargs):
        return False

    def validate_redirect_uri(self, client_id, redirect_uri, request, *args, **kwargs):
        return redirect_uri == CALLBACK

    def get_default_redirect_uri(self, client_id, request, *args, **kwargs):
        return CALLBACK

    def confirm_redirect_uri(self, client_id, code, redirect_uri, client, request, *args, **kwargs):
        return redirect_uri == CALLBACK

    def validate_response_type(self, client_id, response_type, client, request, *args, **kwargs):
        return response_type == "code"

    def validate_grant_type(self, client_id, grant_type, client, request, *args, **kwargs):
        return grant_type in ("authorization_code", "refresh_token")

    def is_pkce_required(self, client_id, request):
        return True

    def validate_scopes(self, client_id, scopes, client, request, *args, **kwargs):
        return READ in scopes and set(scopes) <= set(self.allowed)

    def get_default_scopes(self, client_id, request, *args, **kwargs):
        return [READ]

    def save_authorization_code(self, client_id, code, request, *args, **kwargs):
        _put(
            self.c,
            "code",
            code["code"],
            {
                "client": client_id,
                "resource": self.origin + "/mcp",
                "scopes": request.scopes,
                "owner": request.user,
                "challenge": request.code_challenge,
            },
            120,
        )

    def validate_code(self, client_id, code, client, request, *args, **kwargs):
        grant = _lookup(self.c, "code", code)
        if not _bound(self.current, self.origin, self.allowed, grant) or grant["client"] != client_id:
            return False
        request.user = grant["owner"]
        request.scopes = grant["scopes"]
        return True

    def get_code_challenge(self, code, request):
        return _lookup(self.c, "code", code)["challenge"]

    def get_code_challenge_method(self, code, request):
        return "S256"

    def invalidate_authorization_code(self, client_id, code, request, *args, **kwargs):
        self.c.execute("DELETE FROM grants WHERE kind='code' AND digest=?", (_digest(code),))

    def validate_refresh_token(self, refresh_token, client, request, *args, **kwargs):
        entry = _lookup(self.c, "refresh", refresh_token)
        if (
            not _bound(self.current, self.origin, self.allowed, entry)
            or entry["client"] != client.client_id
        ):
            return False
        request.user = entry["owner"]
        return True

    def get_original_scopes(self, refresh_token, request, *args, **kwargs):
        return _lookup(self.c, "refresh", refresh_token)["scopes"]

    def is_within_original_scope(self, request_scopes, refresh_token, request, *args, **kwargs):
        return False

    def rotate_refresh_token(self, request):
        return True

    def save_bearer_token(self, token, request, *args, **kwargs):
        grant = dict(
            client=request.client.client_id,
            resource=self.origin + "/mcp",
            owner=request.user,
            scopes=request.scopes,
        )
        if request.grant_type == "refresh_token":
            self.c.execute(
                "DELETE FROM grants WHERE kind='refresh' AND digest=?", (_digest(request.refresh_token),)
            )
        _put(self.c, "access", token["access_token"], grant, token["expires_in"])
        if "refresh_token" in token:
            _put(self.c, "refresh", token["refresh_token"], grant, 30 * 86400)


@web.after_request
def protect(response):
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Content-Security-Policy"] = (
        "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; frame-ancestors 'none'; form-action 'self' https://chatgpt.com"
    )
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@web.get("/.well-known/oauth-protected-resource")
@web.get("/.well-known/oauth-protected-resource/mcp")
def resource():
    _, origin, scopes = config()
    return dict(
        resource=origin + "/mcp",
        authorization_servers=[origin],
        scopes_supported=scopes,
        bearer_methods_supported=["header"],
    )


@web.get("/.well-known/oauth-authorization-server")
def discovery():
    _, origin, scopes = config()
    return dict(
        issuer=origin,
        authorization_endpoint=origin + "/oauth/authorize",
        token_endpoint=origin + "/oauth/token",
        registration_endpoint=origin + "/oauth/register",
        authorization_response_iss_parameter_supported=True,
        grant_types_supported=["authorization_code", "refresh_token"],
        response_types_supported=["code"],
        code_challenge_methods_supported=["S256"],
        scopes_supported=scopes,
        token_endpoint_auth_methods_supported=["none"],
    )


def _small(mime):
    if request.mimetype != mime or not 0 < (request.content_length or 0) <= 8192:
        abort(400)


@web.post("/oauth/register")
def register():
    current, _, scopes = config()
    _small("application/json")
    body = request.get_json(silent=True)
    if (
        not isinstance(body, dict)
        or body.get("redirect_uris") != [CALLBACK]
        or body.get("token_endpoint_auth_method", "none") != "none"
    ):
        return {"error": "invalid_client_metadata"}, 400
    client = secrets.token_urlsafe(24)
    with _store(current) as c:
        if c.execute("SELECT count(*) FROM grants WHERE kind='client'").fetchone()[0] >= 128:
            return {"error": "registration limit"}, 429
        _put(c, "client", client, {"redirect": CALLBACK}, 365 * 86400)
    return dict(
        client_id=client,
        redirect_uris=[CALLBACK],
        token_endpoint_auth_method="none",
        grant_types=["authorization_code", "refresh_token"],
        response_types=["code"],
        scope=" ".join(scopes),
    ), 201


def _unique(args):
    return all(len(args.getlist(k)) == 1 for k in args)


@web.route("/oauth/authorize", methods=["GET", "POST"])
def authorize():
    current, origin, allowed = config()
    args = request.args
    if (
        len(request.query_string) > 4096
        or not _unique(args)
        or args.get("response_type") != "code"
        or args.get("redirect_uri") != CALLBACK
        or args.get("resource") != origin + "/mcp"
        or args.get("code_challenge_method") != "S256"
        or args.get("response_mode", "query") != "query"
        or not re.fullmatch(r"[A-Za-z0-9_-]{43}", args.get("code_challenge", ""))
        or not args.get("state")
        or len(args["state"]) > 1024
    ):
        return {"error": "invalid_request"}, 400
    uri = origin + "/oauth/authorize?" + urlencode(args.to_dict())
    with _store(current) as c:
        server = WebApplicationServer(Validator(c, current, origin, allowed))
        try:
            scopes, _ = server.validate_authorization_request(uri)
        except OAuth2Error:
            return {"error": "invalid_request"}, 400
        expected = _owner(current, scopes)
        if not expected:
            return {"error": "access_not_configured"}, 403
        if request.method == "GET":
            nonce = secrets.token_urlsafe(32)
            csrf = hmac.digest(nonce.encode(), uri.encode(), "sha256").hex()
            response = make_response(
                render_template("coach_consent.html", csrf=csrf, write=WRITE in scopes)
            )
            response.set_cookie(COOKIE, nonce, max_age=300, secure=True, httponly=True, samesite="Lax")
            return response
        _small("application/x-www-form-urlencoded")
        nonce = request.cookies.get(COOKIE)
        if (
            not nonce
            or request.headers.get("Origin") != origin
            or not _unique(request.form)
            or not hmac.compare_digest(
                request.form.get("csrf", "").encode(),
                hmac.digest(nonce.encode(), uri.encode(), "sha256").hex().encode(),
            )
        ):
            abort(403)
        if request.form.get("decision") != "allow":
            location = (
                CALLBACK + "?" + urlencode(dict(iss=origin, error="access_denied", state=args["state"]))
            )
        else:
            if not hmac.compare_digest(request.form.get("key", "").encode(), expected.encode()):
                return {"error": "access_denied"}, 403
            headers, _, status = server.create_authorization_response(
                uri, scopes=scopes, credentials={"user": _digest(expected)}
            )
            if status != 302 or not headers.get("Location", "").startswith(CALLBACK + "?"):
                return {"error": "invalid_request"}, 400
            location = headers["Location"] + "&" + urlencode({"iss": origin})
        response = make_response("", 302, {"Location": location})
        response.delete_cookie(COOKIE, secure=True, httponly=True, samesite="Lax")
        return response


@web.post("/oauth/token")
def token():
    current, origin, allowed = config()
    _small("application/x-www-form-urlencoded")
    form = request.form
    if (
        not _unique(form)
        or form.get("resource") != origin + "/mcp"
        or not form.get("client_id")
        or (
            "scope" in form
            and (READ not in form["scope"].split() or not set(form["scope"].split()) <= set(allowed))
        )
        or form.get("grant_type") not in ("authorization_code", "refresh_token")
        or (
            form["grant_type"] == "authorization_code"
            and (
                form.get("redirect_uri") != CALLBACK
                or not re.fullmatch(r"[A-Za-z0-9._~-]{43,128}", form.get("code_verifier", ""))
            )
        )
        or (form["grant_type"] == "refresh_token" and not form.get("refresh_token"))
    ):
        return {"error": "invalid_request"}, 400
    with _store(current) as c:
        server = WebApplicationServer(Validator(c, current, origin, allowed), token_expires_in=1800)
        try:
            headers, body, status = server.create_token_response(
                origin + "/oauth/token",
                body=urlencode(form.to_dict()),
                headers={"Content-Type": request.mimetype},
            )
        except OAuth2Error:
            return {"error": "invalid_grant"}, 400
        return body, status, headers
