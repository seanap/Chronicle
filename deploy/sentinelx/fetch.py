"""Resolve the reviewed upstream release at build time. No downloads at startup."""

import hashlib
import urllib.request
from pathlib import Path

CORE = "c30da622a56db11059394fc341fad44d61267cb4"
PROTOCOL = "0894b18e7793d8289b9f36421b2766664edcefde"
INSTALLER = "918fa351cf1c487780e732f1ec50c49f8d0bcfa4"
GITHUB = "https://codeload.github.com/pensados/sentinelx-cloud-"
RAW = f"https://raw.githubusercontent.com/pensados/sentinelx-cloud-installer/{INSTALLER}/"
SOURCES = {
    "core.tar.gz": (
        GITHUB + "core/tar.gz/" + CORE,
        "5481650c683beb645711e8e4a284957038ab38353ea05acb19255ff4ebaf4594",
    ),
    "protocol.tar.gz": (
        GITHUB + "protocol/tar.gz/" + PROTOCOL,
        "cfb5f18e7b428e4e23d4a3bffd51548a8ae95215bf8b8020121e9da624731d28",
    ),
    "enroll.py": (RAW + "enroll.py", "432f6c76e82fed859502a2d9d672b1b555ba6ee47c75c9d393c1914841892e65"),
    "LICENSE": (RAW + "LICENSE", "0d38e4c26f22041f24855b022ea5e3f04ecbed9c1890ac7dbbbe4b7614bb6aa8"),
}

if __name__ == "__main__":
    for name, (url, digest) in SOURCES.items():
        with urllib.request.urlopen(url, timeout=45) as response:
            body = response.read(16 * 1024 * 1024)
        if hashlib.sha256(body).hexdigest() != digest:
            raise SystemExit("Unexpected upstream bytes for " + name)
        Path(name).write_bytes(body)
