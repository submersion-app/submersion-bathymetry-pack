"""Build every swissBATHY3D lake, with its shore ring, into one release folder.

For each lake, in order of archive size (small first): download the lake
archive, download the swissALTI3D shore ring into cache/swissalti3d/<lake>/,
read the water level from the shore data, and build build/<release>/ch-<lake>.pmtiles.
A lake whose .pmtiles and level file already exist is skipped, so an
interrupted run resumes where it stopped. The run stops before a lake when
the download cache exceeds --cache-limit-gb.

    python pipeline/build_all.py --release v0
    python pipeline/build_all.py --release v0 walensee zugersee
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

from fetch_swisstopo import download, list_lakes, remote_checksum
from water_level import water_level

HERE = Path(__file__).resolve().parent


def dir_bytes(path: Path) -> int:
    return sum(p.stat().st_size for p in path.rglob("*") if p.is_file())


def run(args: list[str]) -> None:
    print("$", " ".join(args), flush=True)
    subprocess.run([sys.executable, *args], check=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("lakes", nargs="*", help="default: every lake swisstopo lists")
    parser.add_argument("--release", required=True)
    parser.add_argument("--cache", type=Path, default=Path("cache"))
    parser.add_argument("--cache-limit-gb", type=float, default=9.0)
    parser.add_argument("--margin", type=float, default=1000)
    parser.add_argument("--resolution", default="2", choices=["0.5", "2"])
    args = parser.parse_args()

    out = Path("build") / args.release
    out.mkdir(parents=True, exist_ok=True)
    assets = [a for a in list_lakes() if not args.lakes or a.lake in args.lakes]
    sizes = {a.lake: remote_checksum(a.href)[1] or 0 for a in assets}
    assets.sort(key=lambda a: sizes[a.lake])

    for asset in assets:
        name = f"ch-{asset.lake}"
        pmtiles = out / f"{name}.pmtiles"
        level_file = out / f"{name}-level.json"
        if pmtiles.exists() and level_file.exists():
            print(f"{asset.lake}: done already", flush=True)
            continue
        used = dir_bytes(args.cache) / 1e9
        if used > args.cache_limit_gb:
            raise SystemExit(f"cache holds {used:.1f} GB, over the limit; stopping")
        t0 = time.perf_counter()
        lake_zip = download(asset, args.cache)
        shore = args.cache / "swissalti3d" / asset.lake
        run([
            str(HERE / "fetch_swissalti3d.py"), str(lake_zip),
            "--resolution", args.resolution, "--margin", str(args.margin),
            "--cache", str(shore),
        ])
        level = water_level(lake_zip, sorted(shore.glob("*.tif")))
        level.update({"lake": asset.lake, "sourceDatetime": asset.datetime,
                      "sourceUpdated": asset.updated, "href": asset.href})
        print(f"{asset.lake}: water level {level}", flush=True)
        run([
            str(HERE / "build_water.py"), str(lake_zip), "--name", name,
            "--shore", str(shore), "--out", str(out),
        ])
        level_file.write_text(json.dumps(level, indent=2))
        print(f"{asset.lake}: finished in {time.perf_counter() - t0:.0f} s", flush=True)


if __name__ == "__main__":
    main()
