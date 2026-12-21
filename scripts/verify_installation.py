"""Disposable, provider-free acceptance journey. Never run on a shared Chronicle engine."""

from __future__ import annotations

import json
import os
import secrets
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

from chronicle_install import base, deployment as deploy

ROOT=Path(__file__).resolve().parents[1]
CTL=ROOT/"scripts/chronicle_ctl.py"

# Executed by the actual upstream SentinelX handler, inside its unprivileged image.
# Do not supply any cloud identity, network or provider credentials.
PROBE=r"""
import asyncio,datetime,json,os,sys,runpy
from pathlib import Path
policy=runpy.run_path("/opt/chronicle/check_policy.py")
path,actions=policy['profile']()
handler=policy["verify"](path,actions=actions)
assert os.geteuid()==10001 and not os.access(path,os.W_OK)
assert not os.path.exists("/app/state") and not os.path.exists("/var/run/docker.sock")
assert not os.access("/var/lib/chronicle-coach",os.W_OK)
async def ask(action,**args):
    reply=await handler({"operation":"call","endpoint":"chronicle","action":action,"params":args})
    assert reply.get("ok"),action
    return reply["result"]

async def acceptance():
    caps=(await ask("query",op="capabilities"))["data"]
    # Even in the opt-in delivery profile, no Garmin account is configured in CI.
    assert set(caps["actions"]) == actions - {"garmin"}
    assert "garmin" not in caps["actions"]
    if "preview" not in actions:
        result=await handler({"operation":"call","endpoint":"chronicle","action":"preview","params":{}})
        assert not result.get("ok")
    assert {"brief","progress","peak","hill_history","fields","aggregate"} <= set(caps["operations"])
    brief=await ask("query",op="brief",date="2025-01-15")
    assert brief["data"]["n"]==1 and abs(brief["data"]["runs"][0]["m"]-2000)<1
    assert len(json.dumps(brief))<7500
    if "preview" in actions:
        examples=(await ask("query",op="capabilities",topic="workouts"))["data"]["preview_examples"]
        batch=await ask("preview",**examples["bulk"])
        assert batch["status"]=="preview" and len(batch["calendar"])==2
        day=str(datetime.date.today()+datetime.timedelta(days=4 if "garmin" in actions else 3))
        draft=await ask("preview",date_local=day,planned_miles=3,
             workout={"label":"Disposable","steps":[{"type":"run","duration":"3mi"}]})
        approval=dict(confirmed=True,draft_id=draft["draft_id"],version=draft["version"])
        assert (await ask("apply",**approval))["status"]=="applied"
        assert (await ask("apply",**approval))["garmin"]=="not_requested"
        data=(await ask("query",op="plan",date=day,days=1))["data"]["days"]
        assert len(data)==1 and len(data[0]["sessions"])==1
        session=data[0]["sessions"][0]
        change=dict(examples["cancel"],date_local=day,ordinal=session["ordinal"],workout_code=session["workout_code"])
        draft=await ask("preview",**change)
        assert (await ask("apply",confirmed=True,draft_id=draft["draft_id"],version=draft["version"]))["plan_changed"]
    print("Upstream restricted handler verified",sorted(actions),len(caps["operations"]))
asyncio.run(acceptance())
"""

DENIED=r"""
import json,socket
s=socket.socket(socket.AF_UNIX)
s.settimeout(5)
try:
    s.connect("/var/lib/chronicle-coach/coach.sock")
    s.sendall(b'{"jsonrpc":"2.0","id":"peer","method":"chronicle.query","params":{"op":"capabilities"}}\n')
    assert not s.recv(512)
except (ConnectionResetError,BrokenPipeError,PermissionError):
    pass
"""


def run(home,*args,success=True):
    result=subprocess.run([sys.executable,"-I",str(CTL),*args,"--candidate","--home",str(home)],
                           stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=360)
    reply=json.loads(result.stdout)
    assert "synthetic-key" not in str(reply)
    assert reply["ok"] is success and result.returncode==(0 if success else 2),reply.get("code","installer failed")
    return reply


def config(home):
    return base.validate(base.read_file(home/"install.json"),local=True)


def browser(c,method="GET",path="config",body=None):
    url=f"http://127.0.0.1:{c['port']}/setup/api/{path}"
    req=urllib.request.Request(url,data=json.dumps(body).encode() if body else None,
                               headers={"Content-Type":"application/json"},method=method)
    with urllib.request.urlopen(req,timeout=10) as response:
        value=response.read()
        assert b"synthetic-key" not in value
        return json.loads(value)


def socket_test(home,c,agent,profile):
    """Use the actual Compose worker and volumes. Probe without enrolling a host."""
    target=dict(c,access=profile,remote=True,agent=agent)
    name=deploy.volume(target,"socket",True)
    deploy.compose(home,target,"up","-d","--no-build","--pull","never",base.WORKER)
    cid=deploy.owned(target)[base.WORKER]["cid"]
    # A socket file can outlive the previous worker across profile switches.
    connect = "import socket; s=socket.socket(socket.AF_UNIX); s.settimeout(2); s.connect('/run/chronicle-coach/coach.sock'); s.close()"
    for _ in range(45):
        if not base.docker("exec",cid,"python","-I","-c",connect,check=False).returncode:
            break
        time.sleep(1)
    else:
        raise RuntimeError("Replacement worker socket did not accept connections")
    mount="type=volume,src="+name+",dst=/var/lib/chronicle-coach,readonly"
    def probe(uid,code):
        result=base.docker("run","--rm","--pull","never","--network","none","--read-only","--cap-drop","ALL",
           "--security-opt","no-new-privileges","--tmpfs","/tmp:rw,nosuid,noexec,size=32m,mode=1777",
           "--mount",mount,"--user",str(uid)+":10001","-e","CHRONICLE_SENTINEL_PROFILE="+profile,
           "--entrypoint","python",agent,"-IB","-c",code,check=False,timeout=45)
        if result.returncode:
            # Only synthetic, offline exceptions, never request or response data.
            lines=result.stderr.decode(errors="replace").splitlines()
            raise RuntimeError("offline handler check failed: "+str([l[:140] for l in lines[-4:]]))
        if result.stdout:
            print(result.stdout.decode().strip())
    probe(10003,DENIED)
    probe(10001,PROBE)
    probe(10001, 'import subprocess;subprocess.run(["python","-IB","/opt/chronicle/agent.py","probe"],check=True)')



def check_form(c):
    """Use the hosted runner's browser if requested. No accounts or real logins."""
    import shutil
    browser=shutil.which("google-chrome") or shutil.which("chromium")
    if os.getenv("CHRONICLE_CHECK_BROWSER")!="1":
        return
    assert browser, "Install Chrome in the disposable runner or disable the browser test."
    with tempfile.TemporaryDirectory() as profile:
        args=[browser,"--headless","--no-first-run","--disable-background-networking",
              "--disable-dev-shm-usage","--no-default-browser-check","--user-data-dir="+profile,
              "--dump-dom","--virtual-time-budget=8000",f"http://localhost:{c['port']}/setup?sources=garmin,strava"]
        page=subprocess.run(args,timeout=40,check=True,capture_output=True).stdout.decode()
        assert all(s in page for s in ('id="field-GARMIN_EMAIL"','id="field-STRAVA_CLIENT_ID"',
                   'id="test-garmin"','Save and sign in','Settings loaded.','Connect Strava OAuth'))
        assert 'id="field-STRAVA_REFRESH_TOKEN"' not in page
        print("Browser rendered selected sign-in fields, status and actions.")


def journey(home,app,agent,replacement=None):
    assert not base.containers(), "Use a disposable Docker engine with no other Chronicle projects."
    assert run(home,"doctor")["installation"]=="new"
    assert run(home,"install","--image",app,success=False)["code"]=="approval"
    assert not (home/"install.json").exists()
    result=run(home,"install","--image",app,"--yes","--sources","garmin,strava")
    assert result["ready"] and result["stage"]=="pending_sources" and not result["remote"]
    c=config(home)
    check_form(c)
    ids=deploy.owned(c)
    assert len(ids)==2
    run(home,"install","--yes","--image",app)
    assert deploy.owned(c)==ids
    assert run(home.parent/"duplicate","install","--yes","--image",app,success=False)["code"]=="existing_project"
    print("Managed local installation and idempotent repeat passed.")
    assert browser(c,"PUT",body={"values":{"TIMEZONE":"America/Chicago","WEATHER_API_KEY":"synthetic-key"}})["secret_presence"]["WEATHER_API_KEY"]
    assert run(home,"status")["restart_required"]
    assert "WEATHER_API_KEY" not in browser(c,path="env")["env"]
    assert run(home,"resume","--yes")["ready"]
    assert browser(c)["values"]["TIMEZONE"]=="America/Chicago"
    assert browser(c)["secret_presence"]["WEATHER_API_KEY"]
    assert not run(home,"status")["restart_required"]
    assert run(home,"verify")["ready"]
    diag=run(home,"diagnostics")
    assert not ({"sources","port","identity","project","home","logs"} & diag.keys())

    # Real decoder, local synthetic FIT, no service account.
    fixture=(ROOT/"tests/coach_support.py").read_text().split("class Garmin:")[0]+"""
from pathlib import Path
root=Path('/app/state/coach/inbox')
root.mkdir(exist_ok=True,parents=True)
(root/'verification.fit').write_bytes(fit(gps=True))
"""
    worker=deploy.owned(c)[base.WORKER]["cid"]
    base.docker("exec","-i",worker,"python","-B","-",input=fixture.encode())
    base.docker("exec",worker,"python","-m","coach_service.manage","scan")
    assert run(home,"status")["coach"]=="indexed"
    print("Persistent Sources, redacted diagnostics and synthetic FIT ingestion passed.")
    socket_test(home,c,agent,"read")
    socket_test(home,c,agent,"plan")
    socket_test(home,c,agent,"deliver")
    deploy.up(home,c)
    snap=run(home,"backup","--yes")["backup"]
    assert run(home,"verify")["ready"]
    browser(c,"PUT",body={"values":{"TIMEZONE":"UTC"}})
    restored=run(home,"restore","--backup",snap,"--yes")
    assert restored["access"]=="read" and not restored["remote"]
    assert browser(c)["values"]["TIMEZONE"]=="America/Chicago"
    assert run(home,"verify")["coach"]=="indexed"
    assert config(home)["volume"]!=c["volume"]
    print("Cold backup and checked SQLite restore into a clean volume passed.")
    # Pass a different local build for a cross-version drill. On clean CI
    # runners an ephemeral alias exercises the same volume switch and restore.
    new_tag=replacement or "chronicle-candidate:replacement-"+secrets.token_hex(6)
    if replacement:
        assert base.output("image","inspect","--format","{{.Id}}",app)!=base.output("image","inspect","--format","{{.Id}}",new_tag)
    else:
        base.docker("image","tag",app,new_tag)
    try:
        assert run(home,"update","--image",new_tag,"--yes")["ready"]
        assert run(home,"verify")["coach"]=="indexed"
        assert run(home,"rollback","--yes")["release"]==app
        assert run(home,"verify")["coach"]=="indexed"
    finally:
        if not replacement:
            base.docker("image","rm",new_tag,check=False)
    # Interrupted operation. No provider access available even after resume.
    before=config(home)
    base.atomic(home/"pending.json",dict(previous=before,attempt=before))
    deploy.stop(home,before)
    assert run(home,"resume","--yes")["ready"]
    assert not (home/"pending.json").exists()
    assert run(home,"uninstall","--yes")["active"] is False
    assert run(home,"uninstall","--yes")["active"] is False
    assert not deploy.owned(config(home))
    assert run(home,"resume","--yes")["coach"]=="indexed"
    print("Update, rollback, interruption, repeat removal and recovery passed.")


def main():
    app,agent,*other=sys.argv[1:]
    assert len(other)<=1
    with tempfile.TemporaryDirectory() as tmp:
        home=Path(tmp).resolve()/"install"
        try:
            journey(home,app,agent,*other)
        finally:
            if (home/"install.json").is_file():
                c=config(home)
                deploy.stop(home,dict(c,remote=True,agent=agent),remove=True)
                # Only discard disposable resources owned by this random CI project.
                label=base.LABEL+"="+c["project"]
                names=base.output("volume","ls","-q","--filter","label="+label).splitlines()
                for name in names:
                    if name.startswith(c["project"]+"-"):
                        base.docker("volume","rm",name)


if __name__=="__main__":
    main()
