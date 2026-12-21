"""Enroll only the isolated agent through a single-use local browser callback."""

from __future__ import annotations

import http.server
import json
import secrets
import time
import urllib.parse
import webbrowser

from .base import HUB, need
from .deployment import paired_agent, private_run, save_config, volume
from .recovery import swap


def enroll_browser(host, headless=False):
    """Official browser redirect. Receive its fragment only on the user's loopback.

    No query strings, login URLs, fragments, cookies or token responses are logged.
    On a remote server, forward this ephemeral port through the user's SSH session.
    """
    nonce = secrets.token_hex(24)

    class Callback(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def page(self, body, status=200):
            self.send_response(status)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'none'; script-src 'nonce-"
                + nonce
                + "'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
            )
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(body.encode())

        def do_GET(self):
            if self.path != "/" or self.headers.get("Host") != address:
                return self.page("Open the original local address.", 403)
            self.page(
                """<!doctype html><meta charset="utf-8"><title>Chronicle</title>
<h1>Connect Chronicle to SentinelX</h1>
<p>Use your own SentinelX account. This agent can read running data. Planning and delivery require separate permission.</p>
<a id="auth" href="AUTH">Sign in with SentinelX</a>
<p id="note"></p>
<script nonce="NONCE">
const data = new URLSearchParams(location.hash.slice(1));
history.replaceState({}, "", "/");
const token=data.get("token"), note=document.getElementById("note");
if(token && sessionStorage.getItem("started")==="NONCE"){
  document.getElementById("auth").hidden=true;
  sessionStorage.removeItem("started");
  fetch("/finish",{method:"POST",headers:{"Content-Type":"application/json","X-Session":"NONCE"},
    body:JSON.stringify({token})}).then(response=>{
      note.textContent=response.ok ? "Return to Codex to check the connection." : "Please start again.";
    }).catch(()=>note.textContent="This session ended. Ask Codex to resume.");
}else{
  document.getElementById("auth").onclick=()=>sessionStorage.setItem("started","NONCE");
}
</script>""".replace("AUTH", url.replace("&", "&amp;")).replace("NONCE", nonce)
            )

        def do_POST(self):
            if (
                self.path != "/finish"
                or self.headers.get("Host") != address
                or self.headers.get("Origin") != origin
                or self.headers.get("X-Session") != nonce
                or self.headers.get("Content-Type") != "application/json"
            ):
                return self.page("Rejected", 403)
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length < 16000:
                    raise ValueError()
                token = json.loads(self.rfile.read(length))["token"]
                if not isinstance(token, str) or token.count(".") != 2 or len(token) > 15000:
                    raise ValueError()
            except (KeyError, ValueError, TypeError):
                return self.page("Invalid response", 400)
            result.append(token)
            self.page("Received")

    class Listener(http.server.HTTPServer):
        def get_request(self):
            conn, addr = super().get_request()
            conn.settimeout(3)
            return conn, addr

        def handle_error(self, *args):
            pass

    result = []
    with Listener(("127.0.0.1", 0), Callback) as srv:
        address = f"localhost:{srv.server_port}"
        origin = "http://" + address
        url = HUB + "/auth/enroll/start?" + urllib.parse.urlencode(dict(host_id=host, callback=origin + "/"))
        srv.timeout = 1
        if headless or not webbrowser.open(origin + "/"):
            print(
                json.dumps(
                    dict(event="browser_required", url=origin + "/", forward_local_port=srv.server_port)
                ),
                flush=True,
            )
        end = time.monotonic() + 600
        while not result and time.monotonic() < end:
            srv.handle_request()
        need(result, "enrollment_pending", "Run connect again to finish browser authorization.")
    return result.pop()


def agent_job(c, mode, data=None, network=False):
    base = "type=volume,src=" + volume(c, "identity") + ",dst=/var/lib/sentinelx"
    return private_run(
        c["agent"],
        "10001:10001",
        base,
        mode,
        network=network,
        input=json.dumps(data).encode() if data else None,
        timeout=80,
        check=False,
    ).returncode


def connect(home, c, options, arch, local):
    if c["remote"] and not options.renew:
        return c, None
    remote = paired_agent(c["app"], options.agent_image, arch, local)
    target = dict(c, agent=remote, remote=True, access="read", active=True)
    if options.renew:
        target["identity"] = secrets.token_hex(6)
    # Store the enrollment destination before opening the browser. A retry must
    # not create another host if the user already finished sign-in.
    if not c["remote"]:
        c = dict(c, agent=remote, identity=target["identity"])
        save_config(home, c)
    volume(target, "identity", True)
    volume(target, "socket", True)
    code = agent_job(target, "enrolled")
    if code == 3:
        token = enroll_browser(target["project"], options.headless)
        code = agent_job(target, "enroll", dict(host=target["project"], token=token), network=True)
    need(
        code == 0,
        "enrollment_pending",
        "Check the browser login and Docker connectivity, then run connect again.",
    )
    need(
        agent_job(target, "verify", network=True) == 0,
        "enrollment_unverified",
        "Check network and the SentinelX dashboard. Do not create another credential on a network error.",
    )
    return swap(home, c, target)
