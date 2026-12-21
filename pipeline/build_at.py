"""Download and build the Austrian waters listed in pipeline/waters_at.json.

Austrian publishers each use their own portal, reference system and height
datum, so every water is described in waters_at.json: download URL, source
CRS (given as an EPSG code, because the files may lack the datum shift to
WGS84), the publisher's reference water level, and its source entry for the
manifest. A water with a shoreSourceId gets a 1 km shore ring from the BEV
ALS DTM (bev_shore.py).

The servers send no checksum, so a download is kept when its size matches the
server's Content-Length; the SHA-256 of the file used is recorded in the
level file.

    python pipeline/build_at.py --release v0
    python pipeline/build_at.py --release v0 at-woerthersee
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

from rasterio.crs import CRS
from rasterio.warp import transform_bounds

from bev_shore import shore_folder
from build_water import open_lake, union_bounds
from fetch_swisstopo import _get, sha256_of

HERE = Path(__file__).resolve().parent
CONFIG = HERE / "waters_at.json"


def fetch(url: str, target: Path) -> Path:
    with _get(url, method="HEAD") as response:
        length = int(response.headers.get("Content-Length") or 0)
    if target.exists() and length and target.stat().st_size == length:
        print(f"{target.name}: up to date")
        return target
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_suffix(target.suffix + ".part")
    print(f"{target.name}: downloading {length / 1e6:.0f} MB", flush=True)
    with _get(url) as response, partial.open("wb") as out:
        while block := response.read(1 << 20):
            out.write(block)
    if length and partial.stat().st_size != length:
        partial.unlink()
        raise SystemExit(f"{url}: incomplete download")
    partial.replace(target)
    return target


def bbox_wgs84(zip_path: Path, crs: str) -> list[float]:
    lake = open_lake(zip_path)
    try:
        b = union_bounds(lake)
    finally:
        for ds in lake:
            ds.close()
    return [round(v, 5) for v in transform_bounds(CRS.from_user_input(crs), CRS.from_epsg(4326), *b)]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("waters", nargs="*", help="ids from waters_at.json; default all")
    parser.add_argument("--release", required=True)
    parser.add_argument("--cache", type=Path, default=Path("cache/at"))
    args = parser.parse_args()

    config = json.loads(CONFIG.read_text("utf-8"))
    sources = {s["id"]: s for s in config["sources"]}
    out = Path("build") / args.release
    for water in config["waters"]:
        if args.waters and water["id"] not in args.waters:
            continue
        name = water["id"]
        zip_path = fetch(water["url"], args.cache / water["url"].rsplit("/", 1)[-1])
        ids = [water["sourceId"]] + ([water["shoreSourceId"]] if water.get("shoreSourceId") else [])
        cmd = [
            sys.executable, str(HERE / "build_water.py"), str(zip_path),
            "--name", name, "--out", str(out), "--crs", water["crs"],
            "--attribution", "; ".join(sources[i]["attribution"] for i in ids),
        ]
        if water.get("shoreSourceId"):
            cmd += ["--shore", str(shore_folder(name, zip_path, water["crs"], args.cache))]
        subprocess.run(cmd, check=True)
        level = {k: v for k, v in water.items() if k not in ("url",)}
        level.update(
            method="published",
            href=water["url"],
            sourceSha256=sha256_of(zip_path),
            bbox=bbox_wgs84(zip_path, water["crs"]),
        )
        (out / f"{name}-level.json").write_text(json.dumps(level, indent=2, ensure_ascii=False), "utf-8")
        print(f"{name}: done", flush=True)


if __name__ == "__main__":
    main()
