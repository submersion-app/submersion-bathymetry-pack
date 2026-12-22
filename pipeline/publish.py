"""Upload a staged release folder (from make_manifest.py) to a GitHub release.

Uploads every archive (and the outlines file) in build/<release>/upload/
that the manifest lists and the release does not
hold yet, or holds with different content (compared by SHA-256; an asset the
release reports no digest for is uploaded again), and always replaces manifest.json,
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
    data = json.loads(manifest.read_text("utf-8"))
    # asset name -> SHA-256 the manifest promises for it
    listed = {w["asset"]["url"].rsplit("/", 1)[-1]: w["asset"]["sha256"] for w in data["waters"]}
    if "outlines" in data:
        listed[data["outlines"]["url"].rsplit("/", 1)[-1]] = data["outlines"]["sha256"]
    # A release holds at most 1000 assets, so the manifest may spread its assets over
    # several releases of the repository: each asset goes to the release its URL names.
    urls = [w["asset"]["url"] for w in data["waters"]] + ([data["outlines"]["url"]] if "outlines" in data else [])
    tag_of = {}
    for url in urls:
        # https://github.com/<owner>/<repo>/releases/download/<tag>/<name>: the repository must be --repo
        parts = url.split("/")
        if parts[:3] != ["https:", "", "github.com"] or "/".join(parts[3:5]) != args.repo or parts[5:7] != ["releases", "download"]:
            raise SystemExit(f"{url} is not a release asset of {args.repo}; publish.py uploads to that repository only")
        tag_of[parts[-1]] = parts[-2]
    # tag -> asset name -> "sha256:<hex>" digest the release API reports (may be missing)
    remote: dict[str, dict[str, str | None]] = {}
    for tag in {args.release, *tag_of.values()}:
        remote[tag] = {
            a["name"]: a.get("digest")
            for a in json.loads(gh("release", "view", tag, "--repo", args.repo, "--json", "assets"))["assets"]
        }
    for path in sorted([*upload.glob("*.pmtiles"), *upload.glob("*.geojson")]):
        if path.name not in listed:
            continue
        tag = tag_of[path.name]
        # Equal sizes prove nothing: only an identical digest skips the upload.
        if remote[tag].get(path.name) == f"sha256:{listed[path.name]}":
            continue
        print(f"uploading {path.name} to {tag} ({path.stat().st_size / 1e6:.0f} MB)", flush=True)
        gh("release", "upload", tag, str(path), "--repo", args.repo, "--clobber")
    # The manifest goes last, so it never points at an asset that is missing.
    gh("release", "upload", args.release, str(manifest), "--repo", args.repo, "--clobber")
    print(f"manifest.json updated ({len(data['waters'])} waters)")


if __name__ == "__main__":
    main()
