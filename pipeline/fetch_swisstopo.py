"""Download swissBATHY3D lake archives from the swisstopo STAC API.

Lists the lakes swisstopo publishes, or downloads one or more of them into
cache/ and verifies each file against the SHA-256 that swisstopo's server
sends with it (`X-Amz-Meta-Sha256`). An existing file with the right checksum
is not downloaded again.

Usage:
    python pipeline/fetch_swisstopo.py --list
    python pipeline/fetch_swisstopo.py walensee
    python pipeline/fetch_swisstopo.py walensee zuerichsee --cache cache
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import urllib.request
from dataclasses import dataclass
from pathlib import Path

STAC_ITEMS = (
    "https://data.geo.admin.ch/api/stac/v1/collections/"
    "ch.swisstopo.swissbathy3d/items?limit=100"
)
ASSET_SUFFIX = ".esriasciigrid.zip"
USER_AGENT = "submersion-bathymetry-pack"


@dataclass(frozen=True)
class LakeAsset:
    lake: str  # e.g. "walensee"
    item_id: str  # e.g. "swissbathy3d_walensee"
    href: str
    datetime: str
    updated: str


def _get(url: str, method: str = "GET"):
    request = urllib.request.Request(
        url, method=method, headers={"User-Agent": USER_AGENT}
    )
    return urllib.request.urlopen(request, timeout=60)


def list_lakes() -> list[LakeAsset]:
    """Every lake with an ESRI ASCII grid asset, following STAC paging."""
    lakes: list[LakeAsset] = []
    url: str | None = STAC_ITEMS
    while url:
        with _get(url) as response:
            page = json.load(response)
        for feature in page["features"]:
            for asset in feature["assets"].values():
                href = asset["href"]
                if not href.endswith(ASSET_SUFFIX):
                    continue
                props = feature["properties"]
                lakes.append(
                    LakeAsset(
                        lake=feature["id"].removeprefix("swissbathy3d_"),
                        item_id=feature["id"],
                        href=href,
                        datetime=props.get("datetime", ""),
                        updated=props.get("updated", ""),
                    )
                )
        url = next(
            (link["href"] for link in page.get("links", []) if link.get("rel") == "next"),
            None,
        )
    return sorted(lakes, key=lambda a: a.lake)


def remote_checksum(href: str) -> tuple[str | None, int | None]:
    with _get(href, method="HEAD") as response:
        sha = response.headers.get("X-Amz-Meta-Sha256")
        length = response.headers.get("Content-Length")
    return sha, int(length) if length else None


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def download(asset: LakeAsset, cache: Path) -> Path:
    cache.mkdir(parents=True, exist_ok=True)
    target = cache / asset.href.rsplit("/", 1)[-1]
    expected, size = remote_checksum(asset.href)
    if target.exists() and expected and sha256_of(target) == expected:
        print(f"{asset.lake}: up to date ({target})")
        return target

    partial = target.with_suffix(target.suffix + ".part")
    print(f"{asset.lake}: downloading {size / 1e6 if size else 0:.1f} MB")
    with _get(asset.href) as response, partial.open("wb") as out:
        while block := response.read(1 << 20):
            out.write(block)

    actual = sha256_of(partial)
    if expected and actual != expected:
        partial.unlink()
        raise SystemExit(f"{asset.lake}: checksum mismatch ({actual} != {expected})")
    partial.replace(target)
    print(f"{asset.lake}: saved {target} (sha256 {actual[:12]}...)")
    return target


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("lakes", nargs="*", help="lake names as shown by --list")
    parser.add_argument("--list", action="store_true", help="list available lakes")
    parser.add_argument("--cache", type=Path, default=Path("cache"))
    args = parser.parse_args()

    lakes = list_lakes()
    if args.list or not args.lakes:
        for a in lakes:
            print(f"{a.lake:<24} survey {a.datetime[:10]}  updated {a.updated[:10]}")
        return

    by_name = {a.lake: a for a in lakes}
    unknown = [name for name in args.lakes if name not in by_name]
    if unknown:
        sys.exit(f"unknown lake(s): {', '.join(unknown)}; see --list")
    for name in args.lakes:
        download(by_name[name], args.cache)


if __name__ == "__main__":
    main()
