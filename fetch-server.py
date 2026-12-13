#!/usr/bin/env python3
"""Download one Vintage Story server archive during image build.

stable.json (and unstable.json) are keyed by version. Each version has a
linuxserver object with the CDN url and md5. The archive has no top-level
directory; it unpacks straight into /opt/vintagestory.
"""

import hashlib
import json
import os
import sys
import tarfile
import urllib.request
from pathlib import Path

VERSION = os.environ["VS_VERSION"]
CHANNEL = os.environ.get("VS_CHANNEL", "stable")
DEST = Path("/opt/vintagestory")
INDEX_URL = f"https://api.vintagestory.at/{CHANNEL}.json"


def fail(message):
    print(message, file=sys.stderr)
    sys.exit(1)


def load_index():
    with urllib.request.urlopen(INDEX_URL, timeout=60) as resp:
        return json.load(resp)


def download(url, dest, expected_md5):
    hasher = hashlib.md5()
    with urllib.request.urlopen(url, timeout=180) as resp, dest.open("wb") as out:
        while True:
            chunk = resp.read(1024 * 1024)
            if not chunk:
                break
            hasher.update(chunk)
            out.write(chunk)
    got = hasher.hexdigest()
    if got != expected_md5:
        fail(f"md5 mismatch for {dest.name}: got {got}, index says {expected_md5}")


def safe_members(tar):
    for member in tar.getmembers():
        parts = Path(member.name).parts
        if not member.name or member.name.startswith("/") or ".." in parts:
            fail(f"refusing archive path {member.name!r}")
        if member.issym() or member.islnk():
            fail(f"refusing link in archive: {member.name}")
        yield member


def main():
    index = load_index()
    block = index.get(VERSION)
    info = block.get("linuxserver") if isinstance(block, dict) else None
    if not info:
        recent = ", ".join(sorted(index, reverse=True)[:6])
        fail(
            f"no linux server for {VERSION} in {CHANNEL}.json. "
            f"Recent versions there: {recent}"
        )

    url = info["urls"]["cdn"]
    archive = Path("/tmp") / info["filename"]
    print(f"downloading {info['filename']}", flush=True)
    download(url, archive, info["md5"])

    DEST.mkdir(parents=True, exist_ok=True)
    with tarfile.open(archive, "r:gz") as tar:
        kwargs = {}
        if sys.version_info >= (3, 12):
            kwargs["filter"] = "data"
        tar.extractall(DEST, members=safe_members(tar), **kwargs)
    archive.unlink()

    if not (DEST / "VintagestoryServer.dll").is_file():
        fail("archive did not contain VintagestoryServer.dll")
    (DEST / "VERSION").write_text(VERSION + "\n")
    print(f"installed Vintage Story server {VERSION}", flush=True)


if __name__ == "__main__":
    main()
