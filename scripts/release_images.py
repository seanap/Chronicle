"""Assemble the two native test artifacts. The default target is loopback only.

Used by Actions. Docker Hub requires a separate trusted release job, repository,
event, ref and explicit flag. Never rebuild images in a credentialed job.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
from pathlib import Path

ARCHES=("amd64","arm64")
REPO="seanap/chronicle"
LOCAL="localhost:5000/chronicle"
MAIN="refs/heads/main"


def require(condition, error):
    if not condition:
        raise RuntimeError(error)


def release_tags(env):
    ref=env["GITHUB_REF"]
    event=env["GITHUB_EVENT_NAME"]
    require(env.get("GITHUB_ACTIONS")=="true" and env.get("GITHUB_REPOSITORY")=="seanap/Chronicle",
            "Publication is restricted to the maintainer release job.")
    if ref==MAIN and event in {"push","workflow_dispatch"}:
        return ["main","latest"]
    require(event=="push" and re.fullmatch(r"refs/tags/v[a-zA-Z0-9._-]{1,126}",ref),
            "Unexpected release event or branch.")
    return [ref.removeprefix("refs/tags/")]


def output(*args):
    return subprocess.check_output(args,text=True).strip()


def raw(image):
    return json.loads(output("docker","buildx","imagetools","inspect","--raw",image))


def check_index(index, expected):
    children=index.get("manifests",[])
    platforms={(child["platform"]["os"],child["platform"]["architecture"]):child["digest"] for child in children}
    require(len(children)==len(ARCHES) and platforms=={("linux",a):expected[a] for a in ARCHES},
            "Expected exactly the two tested Linux images.")


def load(folder, arch):
    # The input is a Docker image archive, never unpacked into the checkout.
    source=folder/(arch+".tar.zst")
    require(source.is_file() and not source.is_symlink(),"Image archive missing.")
    with subprocess.Popen(["zstd","-dc",str(source)],stdout=subprocess.PIPE) as p:
        subprocess.run(["docker","image","load"],stdin=p.stdout,check=True)
        require(p.wait()==0,"Image decompression failed.")


def assemble(folder,publish):
    sha=os.environ["GITHUB_SHA"]
    require(re.fullmatch("[0-9a-f]{40}",sha),"Missing release revision.")
    repo=REPO if publish else LOCAL
    tags=release_tags(os.environ) if publish else []
    for arch in ARCHES:
        load(folder,arch)
    for kind,marker,prefix in (("sentinel","sentinel","sentinel-"),("candidate","install","sha-")):
        expected={}
        version=prefix+sha
        for arch in ARCHES:
            source=f"chronicle-{kind}:{arch}"
            info=json.loads(output("docker","image","inspect",source))[0]
            labels=info["Config"]["Labels"]
            require(info["Os"]=="linux" and info["Architecture"]==arch and
                    labels.get("org.chronicle."+marker)=="1" and
                    labels.get("org.opencontainers.image.revision")==sha, "Wrong revision, role or architecture.")
            ref=f"{repo}:{version}-{arch}"
            subprocess.run(["docker","image","tag",source,ref],check=True)
            report=output("docker","image","push","--platform","linux/"+arch,ref)
            match=re.search(r"\bdigest:\s*(sha256:[0-9a-f]{64})\b",report)
            require(match,"Image digest missing.")
            digest=match.group(1)
            child=raw(repo+"@"+digest)
            require(child["config"]["digest"]==info["Id"],"Registry image differs from the verified image.")
            expected[arch]=digest
        target=f"{repo}:{version}"
        subprocess.run(["docker","buildx","imagetools","create","--tag",target,
                        *(repo+"@"+d for d in expected.values())],check=True)
        check_index(raw(target),expected)
        print("Verified",version,"for",*ARCHES,flush=True)
    if publish:
        if os.environ["GITHUB_REF"]==MAIN:
            tip=output("gh","api","repos/seanap/Chronicle/commits/main","--jq",".sha")
            require(tip==sha,"A newer main exists. Leave the moving tags unchanged.")
        for tag in ["sha-"+sha[:7],*tags]:
            alias=repo+":"+tag
            subprocess.run(["docker","buildx","imagetools","create","--tag",alias,target],check=True)
            check_index(raw(alias),expected)


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder",type=Path)
    parser.add_argument("--publish",action="store_true")
    args=parser.parse_args()
    assemble(args.folder,args.publish)
