"""Prepare an isolated CI build context and prove private paths stay untracked."""

import argparse
import re
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CANARIES = [
    ".env.production",
    "secrets/client.json",
    "token.json",
    "coach_service/ids.json",
    "examples.json",
    "archive.FiT",
    "workout.ZiP",
    "coach.db",
    "coach.db-wal",
    "coach/inbox/run.fit",
    "coach/state/canary.py",
    "static/notes/diary.md",
    "static/private/token.json",
    "chronicle/state/local.py",
    "coach_service/state/local.py",
    "coach_service/inbox/run.zip",
    "templates/notes/private.html",
    "local/personal-notes.txt",
    "static/credentials.json",
    "static/secret.sqlite3",
    "data/inbox/sample.zip",
]
PRIVATE = re.compile(
    r"(?i)(?:^|/)(?:state/|inbox/|data/|private/|notes/|coach-private/|garmin_tokens/|"
    r"(?:examples|client|ids|.*token.*|.*credential.*|client_secret.*)\.json$|"
    r"\.env[^/]*$|[^/]+\.(?:fit|zip|db(?:-.*)?|sqlite.*|pem|key|p12)$)"
)


def git(*args):
    return subprocess.check_output(["git", *args], cwd=ROOT).decode("utf8")


def check():
    tracked = git("ls-files", "-z").strip("\0").split("\0")
    private = [
        f
        for f in tracked
        if PRIVATE.search(f) and f not in (".env.example", "ai/chronicle_companion/.env.example")
    ]
    if private:
        raise RuntimeError(
            f"{len(private)} private-looking paths in Git. Inspect locally before building"
        )
    for name in CANARIES:
        if not git("check-ignore", "--no-index", name).strip():
            raise RuntimeError(f"Missing ignore rule for synthetic path {name}")
    print(f"Checked {len(tracked)} tracked paths and {len(CANARIES)} synthetic private paths.")


def prepare(folder):
    folder = folder.resolve()
    if folder.is_relative_to(ROOT):
        raise ValueError("Use an empty, new directory outside the checkout")
    folder.mkdir(mode=0o700, parents=True, exist_ok=False)
    for pattern in (
        "Dockerfile",
        ".dockerignore",
        "requirements.txt",
        "chronicle/*.py",
        "chronicle/stat_modules/*.py",
        "coach_service/*.py",
        "templates/*.html",
        "static/*.js",
        "static/*.css",
        "static/*.webmanifest",
        "static/*.png",
        "static/icons/*.png",
        "ai/chronicle_companion/prompts/*.md",
        "ai/editor_assistant/SYSTEM_PROMPT.md",
    ):
        for p in ROOT.glob(pattern):
            if p.is_symlink() or not p.resolve().is_relative_to(ROOT):
                raise ValueError("Refusing linked build input")
            dest = folder / p.relative_to(ROOT)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(p, dest)
    for name in CANARIES:
        p = folder / name
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("xb") as fp:
            fp.write(b"chronicle-private-canary-51f39bd3")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", nargs="?", type=Path)
    args = parser.parse_args()
    check()
    if args.output:
        prepare(args.output)
