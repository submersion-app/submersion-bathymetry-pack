"""Upload a staged release folder (from make_manifest.py) to a GitHub release.

Uploads every archive in build/<release>/upload/ that the release does not
hold yet, or holds with a different size, and always replaces manifest.json,
so lakes can be published one by one while a long build is still running.
Needs the GitHub CLI (`gh`), logged in with write access to the repository.

    python pipeline/publish.py --release v0 --repo <owner>/submersion-bathymetry-pack
"""

from __future__ import annotations

import argparse
import json
import subprocess
from pathlib import Path


def gh(*args: str) -> str:
    return subprocess.run(["gh", *args], check=True, capture_output=True, text=True).stdout


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--release", required=True)
    parser.add_argument("--repo", required=True)
    args = parser.parse_args()

    upload = Path("build") / args.release / "upload"
    manifest = upload / "manifest.json"
    if not manifest.exists():
        raise SystemExit(f"{manifest} missing; run make_manifest.py first")
    listed = {w["asset"]["url"].rsplit("/", 1)[-1] for w in json.loads(manifest.read_text("utf-8"))["waters"]}
    remote = {
        a["name"]: a["size"]
        for a in json.loads(gh("release", "view", args.release, "--repo", args.repo, "--json", "assets"))["assets"]
    }
    for path in sorted(upload.glob("*.pmtiles")):
        if path.name not in listed:
            continue
        if remote.get(path.name) == path.stat().st_size:
            continue
        print(f"uploading {path.name} ({path.stat().st_size / 1e6:.0f} MB)", flush=True)
        gh("release", "upload", args.release, str(path), "--repo", args.repo, "--clobber")
    # The manifest goes last, so it never points at an asset that is missing.
    gh("release", "upload", args.release, str(manifest), "--repo", args.repo, "--clobber")
    print(f"manifest.json updated ({len(listed)} waters)")


if __name__ == "__main__":
    main()
