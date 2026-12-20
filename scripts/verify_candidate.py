"""Run with a local image on a Linux Docker host. No registry pushes or host ports.

This always creates a unique Compose project from the repository defaults and
uses disposable, synthetic data. It never reads the operator's Compose or .env.
"""

import argparse
import datetime as dt
import json
import os
import secrets
import shutil
import subprocess
import tarfile
import tempfile
import uuid
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
DOCKGE = ROOT / "deploy" / "dockge"
CANARY = b"chronicle-private-canary-51f39bd3"


def command(*args, stdin=None, show=False, env=None):
    result = subprocess.run(
        args,
        text=True,
        input=stdin,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=240,
        env=env,
    )
    if result.returncode:
        # Only pass through the last part of Docker's diagnostic. Never print stdin.
        raise RuntimeError(f"{args[0]} {args[1]} failed: {result.stderr[-1500:]}")
    if show:
        print(result.stdout.strip(), flush=True)
    return result.stdout.strip()


def audit_image(image, folder):
    target = folder / "image.tar"
    command("docker", "image", "save", "-o", str(target), image)
    expected = {"requirements.txt"}
    for pattern in (
        "chronicle/*.py",
        "chronicle/stat_modules/*.py",
        "coach_service/*.py",
        "static/*.css",
        "static/*.js",
        "static/*.png",
        "static/*.webmanifest",
        "static/icons/*.png",
        "templates/*.html",
        "ai/chronicle_companion/prompts/*.md",
        "ai/editor_assistant/SYSTEM_PROMPT.md",
    ):
        expected.update(p.relative_to(ROOT).as_posix() for p in ROOT.glob(pattern))
    found = set()
    with tarfile.open(target, "r") as image_tar:
        manifest = json.load(image_tar.extractfile("manifest.json"))
        if len(manifest) != 1:
            raise AssertionError("Expected a single locally loaded image")
        for name in manifest[0]["Layers"]:
            with tarfile.open(fileobj=image_tar.extractfile(name), mode="r|*") as layer:
                for item in layer:
                    path = item.name.removeprefix("./").lstrip("/")
                    if not path.startswith("app/") or item.isdir():
                        continue
                    relative = path[4:]
                    if relative not in expected or not item.isfile():
                        raise AssertionError(f"Unexpected application layer entry {relative!r}")
                    body = layer.extractfile(item).read()
                    if CANARY in body:
                        raise AssertionError("Private canary in application layer")
                    if body != (ROOT / relative).read_bytes():
                        raise AssertionError(f"Runtime file differs from candidate source {relative!r}")
                    found.add(relative)
    if expected != found:
        raise AssertionError(f"Missing runtime files {sorted(expected - found)}")
    target.unlink()
    print(
        "Image layers match",
        len(found),
        "runtime files. No unexpected application entries or canaries.",
        flush=True,
    )


def stage(image, previous, folder):
    project = "chroniclecheck" + uuid.uuid4().hex[:12]
    compose = folder / "compose.yaml"
    env_file = folder / ".env"
    data = folder / "data"
    data.mkdir()
    read = secrets.token_urlsafe(32)
    write = secrets.token_urlsafe(32)
    uid = os.getuid() or 1000
    gid = os.getgid() or 1000
    socket_dir = folder / "coach-socket"
    socket_dir.mkdir(mode=0o750)
    if os.getuid() == 0:
        os.chown(socket_dir, uid, gid)
    hour = dt.datetime.now(dt.timezone.utc).hour
    env_file.write_text(f"""STATE_DIR=/app/state
TIMEZONE=UTC
COACH_TZ=America/New_York
ENABLE_GARMIN=false
ENABLE_INTERVALS=false
ENABLE_WEATHER=false
ENABLE_SMASHRUN=false
ENABLE_AGENT_CONTROL_API=true
AGENT_CONTROL_READ_API_KEY={read}
AGENT_CONTROL_WRITE_API_KEY={write}
ENABLE_COACH=true
ENABLE_COACH_GARMIN_SYNC=false
COACH_PUBLIC_ORIGIN=https://chronicle.example.invalid
COACH_MCP_WRITES=false
ENABLE_QUIET_HOURS=true
QUIET_HOURS_START={hour}
QUIET_HOURS_END={(hour + 3) % 24}
STRAVA_CLIENT_ID=1234
STRAVA_CLIENT_SECRET=disposable
STRAVA_REFRESH_TOKEN=disposable
""")
    env_file.chmod(0o600)
    (data / "dashboard_data.json").write_text(
        json.dumps(
            dict(
                activities=[],
                years=[],
                types=[],
                aggregates={},
                generated_at=dt.datetime.now(dt.timezone.utc).isoformat(),
            )
        )
    )
    if os.getuid() == 0:
        for entry in (data, env_file, data / "dashboard_data.json"):
            os.chown(entry, uid, gid)

    env = {
        k: v
        for k, v in os.environ.items()
        if k
        in ("PATH", "DOCKER_HOST", "DOCKER_CONFIG", "HOME", "DOCKER_CONTEXT", "XDG_RUNTIME_DIR", "LANG")
    }

    def dc(*args, stdin=None):
        return command(
            "docker",
            "compose",
            "--project-name",
            project,
            "--project-directory",
            str(folder),
            "--env-file",
            str(env_file),
            "-f",
            str(compose),
            *args,
            stdin=stdin,
            env=env,
        )

    api = "chronicle-api"
    worker = "chronicle-worker"

    def render(tag, *, with_drive=False):
        document = yaml.safe_load((DOCKGE / "compose.yaml").read_text())
        if tag == image:
            overlay = yaml.safe_load((DOCKGE / "sentinel.optional.yaml").read_text())["services"][worker]
            mount = overlay["volumes"][0]
            mount["source"] = str(socket_dir)
            document["services"][worker]["volumes"].append(mount)
            document["services"][worker]["environment"] = {
                **overlay["environment"],
                "COACH_SENTINEL_UID": str(uid),
                "COACH_SENTINEL_WRITES": "true",
            }
        if with_drive:
            drive = yaml.safe_load((DOCKGE / "drive.optional.yaml").read_text())
            document["services"].update(drive["services"])
        for name, service in document["services"].items():
            service.pop("build", None)
            service.pop("container_name", None)
            service.pop("ports", None)
            service.update(
                image=tag, user=f"{uid}:{gid}", network_mode="none", restart="no", pull_policy="never"
            )
            service["healthcheck"].update(interval="3s", start_period="3s", retries=8)
        compose.write_text(yaml.safe_dump(document, sort_keys=False))
        dc("config", "--quiet")

    def start(tag):
        render(tag)
        dc("up", "-d", "--no-build", "--pull", "never", "--wait", "--wait-timeout", "120")
        expected = command("docker", "image", "inspect", tag, "--format", "{{.Id}}")
        for service in (worker, api):
            ids = dc("ps", "-q", service).splitlines()
            if len(ids) != 1:
                raise AssertionError("Expected one running container per service")
            status = command(
                "docker",
                "inspect",
                ids[0],
                "--format",
                "{{.Image}} {{.State.Health.Status}} {{.HostConfig.NetworkMode}}",
            )
            if status != f"{expected} healthy none":
                raise AssertionError(f"Unexpected state for {service}: {status}")
        print(tag, expected, "API /ready and worker healthy. No published ports.", flush=True)

    def run(service, code):
        return dc("exec", "-T", service, "python", "-", stdin=code)

    seed = """
from chronicle.config import Settings
from chronicle.storage import set_runtime_value
s=Settings.from_env()
set_runtime_value(s.processed_log_file,"candidate.original",{"ok":True})
"""
    verify = """
from chronicle.config import Settings
from chronicle.storage import get_runtime_value
s=Settings.from_env()
assert get_runtime_value(s.processed_log_file,"candidate.original")=={"ok":True}
"""
    # Deterministic bytes exercise the index without fabricating a provider response.
    ingest = (
        (ROOT / "tests/coach_support.py").read_text().split("class Garmin:")[0]
        + """
from pathlib import Path
root=Path("/app/state/coach/inbox")
root.mkdir(parents=True,exist_ok=True)
(root/"verification.fit").write_bytes(fit(gps=True))
"""
    )
    local_probe = """
import json, socket
def ask(action,params):
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(10)
        client.connect("/run/chronicle-coach/coach.sock")
        msg=dict(jsonrpc="2.0",id="candidate",method="chronicle."+action,params=params)
        client.sendall(json.dumps(msg).encode()+bytes([10]))
        with client.makefile("rb") as stream:
            reply=json.loads(stream.readline(8192))
        assert reply["id"]=="candidate"
        return reply
caps=ask("query",{"op":"capabilities"})["result"]["data"]
assert set(caps["actions"])=={"query","preview","status","apply"}
assert "hill_history" in caps["operations"]
assert "error" in ask("exec",{})
assert "error" in ask("apply",{"confirmed":False})
brief=ask("query",{"op":"brief","date":"2025-01-15"})["result"]["data"]
assert brief["n"]==1
"""
    probe = (
        verify
        + """
import json, os, urllib.request, urllib.error, datetime
def call(name,payload,scope="READ"):
    key=os.environ[f"AGENT_CONTROL_{scope}_API_KEY"]
    req=urllib.request.Request("http://127.0.0.1:1609/agent-control/coach/"+name,
        data=json.dumps(payload).encode(),headers={"Content-Type":"application/json","X-Chronicle-Agent-Key":key})
    with urllib.request.urlopen(req,timeout=6) as response:
        assert response.headers["Cache-Control"]=="no-store"
        return json.load(response)
data=call("query",{"op":"mile","date":"2025-01-15"})["data"]
assert data["result"]["mile_s"]==321.87
assert call("query",{"op":"week","date":"2025-01-15","days":1})["data"]["n"]==1
day=str(datetime.date.today()+datetime.timedelta(days=3))
"""
    )
    create = (
        probe
        + """
draft=call("preview",dict(date_local=day,planned_miles=3,workout=dict(label="Disposable",
           steps=[dict(type="run",duration="3mi")])))
approval=dict(confirmed=True,draft_id=draft["draft_id"],version=draft["version"])
assert call("apply",approval,"WRITE")["status"]=="applied"
assert call("apply",approval,"WRITE")["garmin"]=="not_requested"
try:
    call("garmin",approval,"WRITE")
except urllib.error.HTTPError as e:
    assert e.code==403
else:
    raise AssertionError("Garmin delivery must default off")
"""
    )
    check_plan = (
        probe
        + """
plan=call("query",dict(op="plan",date=day))["data"]["days"]
assert len(plan)==1 and len(plan[0]["sessions"])==1 and plan[0]["planned_total_miles"]==3
"""
    )
    web_probe = """
import os, re, urllib.parse, http.client, json, base64, hashlib, secrets
host="chronicle.example.invalid"
origin="https://"+host
resource=origin+"/mcp"
def send(method,path,data=None,headers=None):
    c=http.client.HTTPConnection("127.0.0.1",1609,timeout=8)
    c.request(method,path,body=data,headers={"Host":host,"X-Forwarded-Proto":"https",**(headers or {})})
    r=c.getresponse()
    body=r.read()
    c.close()
    return r,body
r,body=send("GET","/.well-known/oauth-protected-resource/mcp")
assert r.status==200 and json.loads(body)["resource"]==resource
r,body=send("POST","/mcp")
assert r.status==401 and "resource_metadata" in r.getheader("WWW-Authenticate")
verifier=secrets.token_urlsafe(48)
challenge=base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
client=dict(client_id="chronicle-chatgpt",redirect_uri="https://chatgpt.com/connector_platform_oauth_redirect",resource=resource)
url="/oauth/authorize?"+urllib.parse.urlencode(dict(**client,code_challenge=challenge,
    code_challenge_method="S256",response_type="code",state="disposable",scope="chronicle.read"))
r,body=send("GET",url)
assert r.status==200
cookie=r.getheader("Set-Cookie").split(";")[0]
csrf=re.search('name="csrf" value="(.*?)"',body.decode()).group(1)
form={"Content-Type":"application/x-www-form-urlencoded"}
r,_=send("POST",url,urllib.parse.urlencode(dict(csrf=csrf,key=os.environ["AGENT_CONTROL_READ_API_KEY"],
             decision="allow")),{**form,"Cookie":cookie,"Origin":origin})
assert r.status==302
redirect=urllib.parse.urlsplit(r.getheader("Location"))
assert redirect.hostname=="chatgpt.com"
params=urllib.parse.parse_qs(redirect.query)
assert params["iss"]==[origin] and params["state"]==["disposable"]
r,body=send("POST","/oauth/token",urllib.parse.urlencode(dict(**client,grant_type="authorization_code",
    code=params["code"][0],code_verifier=verifier)),form)
assert r.status==200
headers={"Content-Type":"application/json","Authorization":"Bearer "+json.loads(body)["access_token"]}
r,body=send("POST","/mcp",json.dumps(dict(jsonrpc="2.0",method="tools/call",id=1,
     params=dict(name="chronicle_query",arguments={"op":"week","date":"2025-01-15","days":1}))),headers)
assert r.status==200 and json.loads(json.loads(body)["result"]["content"][0]["text"])["data"]["n"]==1
"""
    drive_probe = """
import os,sqlite3
from coach_service.bridge import STATE,reading,snapshot,db,handle
from contextlib import closing
assert not any(k in os.environ for k in ("AGENT_CONTROL_WRITE_API_KEY","GARMIN_PASSWORD","STRAVA_CLIENT_SECRET"))
assert not os.access("/coach-index",os.W_OK)
with reading() as ro,closing(db(STATE/"mailbox.db")) as mailbox:
    assert "coverage" in snapshot(ro)
    result=handle(mailbox,'{"rid":"fixture-001","op":"recent","limit":1}',index=ro)
    assert result["data"][0]["m"]==2000
    try:
        ro.execute("DELETE FROM runs")
    except sqlite3.OperationalError:
        pass
    else:
        raise AssertionError("Read-only mount required")
"""
    try:
        if previous:
            start(previous)
            run(worker, seed)
            dc("down", "--timeout", "5")
            shutil.copytree(data, folder / "backup")
            shutil.copy2(compose, folder / "previous.yaml")
            shutil.copy2(env_file, folder / "previous.env")
        render(image)
        dc("run", "--rm", "--no-deps", "-T", worker, "python", "-", stdin=ingest)
        start(image)
        if not previous:
            run(worker, seed)
        run(worker, local_probe)
        print("Worker Unix socket discovery, FIT brief and action restrictions verified.", flush=True)
        run(api, create)
        run(api, web_probe)
        print(
            "HTTP consent, token exchange and read-only MCP query verified inside Gunicorn.", flush=True
        )
        dc("down", "--timeout", "5")
        drive_state = folder / "coach-drive"
        drive_state.mkdir(mode=0o700)
        if os.getuid() == 0:
            os.chown(drive_state, uid, gid)
        render(image, with_drive=True)
        dc("run", "--rm", "--no-deps", "-T", "chronicle-drive", "python", "-", stdin=drive_probe)
        print(
            "Optional transport reads the closed index without provider keys or write access.",
            flush=True,
        )
        start(image)
        run(worker, local_probe)
        run(api, check_plan)
        check = json.loads(
            dc("exec", "-T", api, "python", "-m", "coach_service.check", "--require-data")
        )
        if not check["has_readable_run"] or check["failed_imports"] or check["inventory_failed"]:
            raise AssertionError("Operator health check failed")
        print("Read-only post-update check verified.", flush=True)
        print(
            "Indexed FIT, approved Plan append, blocked Garmin delivery and state recreation verified.",
            flush=True,
        )
        if previous:
            dc("down", "--timeout", "5")
            data.rename(folder / "candidate-data")
            shutil.copytree(folder / "backup", data)
            shutil.copy2(folder / "previous.env", env_file)
            if os.getuid() == 0:
                for entry in [data, env_file, *data.rglob("*")]:
                    os.chown(entry, uid, gid)
            start(previous)
            if compose.read_bytes() != (folder / "previous.yaml").read_bytes():
                raise AssertionError("Rollback compose mismatch")
            run(
                api,
                verify
                + """
from chronicle.storage import list_plan_days
assert not list_plan_days(s.processed_log_file,start_date="2000-01-01",end_date="2099-01-01")
assert not (s.state_dir/"coach").exists()
""",
            )
            print(
                "Restored previous image, compose, environment and state. Original marker survived.",
                flush=True,
            )
    finally:
        if compose.is_file():
            dc("down", "--timeout", "5", "--remove-orphans")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("image")
    parser.add_argument(
        "--previous", help="An optional locally built baseline for a full rollback drill"
    )
    args = parser.parse_args()
    for tag in (args.image, args.previous):
        if tag and (":" not in tag or tag.endswith(":latest")):
            parser.error("Use explicit disposable local tags")
    with tempfile.TemporaryDirectory(prefix="chronicle-stage-") as tmp:
        folder = Path(tmp)
        audit_image(args.image, folder)
        stage(args.image, args.previous, folder)
