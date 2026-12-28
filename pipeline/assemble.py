"""Assemble a release's manifest.json and outlines.geojson from the catalogue.

Checks the catalogue first (check_catalogue.py, without the network) and
writes nothing if it has a problem. The two files are not committed: they
are built from the catalogue each time, and the same catalogue and tag give
the same bytes.

    python pipeline/assemble.py --release 2026.12.28 --out build/release
        -> build/release/manifest.json     schema version 1, waters sorted by id
           build/release/outlines.geojson  features sorted by id

    --schema0-out build/mirror
        -> build/mirror/manifest.json      the same manifest in schema
                                           version 0 form, for v0/manifest.json
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import catalogue
import check_catalogue


def write_release(release: catalogue.Release, out: Path, schema0_out: Path | None = None) -> list[Path]:
    """Writes the files of a release; returns their paths."""
    out.mkdir(parents=True, exist_ok=True)
    manifest, outlines = out / catalogue.MANIFEST_NAME, out / catalogue.OUTLINES_NAME
    manifest.write_bytes(release.manifest_bytes)
    outlines.write_bytes(release.outlines_bytes)
    written = [manifest, outlines]
    if schema0_out is not None:
        schema0_out.mkdir(parents=True, exist_ok=True)
        mirror = schema0_out / catalogue.MANIFEST_NAME
        mirror.write_bytes(catalogue.manifest_bytes(catalogue.schema0(release.manifest)))
        written.append(mirror)
    return written


def run(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--release", required=True, help="the release tag, such as 2026.12.28")
    parser.add_argument("--out", type=Path, required=True, help="folder for manifest.json and outlines.geojson")
    parser.add_argument("--schema0-out", type=Path, help="folder for the schema version 0 form of the manifest")
    parser.add_argument("--generated", help="YYYY-MM-DD; only needed for a tag that is not a date")
    parser.add_argument("--catalogue", type=Path, default=catalogue.ROOT)
    parser.add_argument("--repo", default=catalogue.REPOSITORY)
    args = parser.parse_args(argv)
    if args.schema0_out is not None and args.schema0_out.resolve() == args.out.resolve():
        parser.error("--schema0-out must be another folder than --out: both files are named manifest.json")
    try:
        cat = catalogue.load(args.catalogue)
        problems = check_catalogue.check(cat, args.repo)
        if problems:
            catalogue.say("\n".join(problems))
            print(f"{len(problems)} problem{'' if len(problems) == 1 else 's'} in the catalogue; nothing written")
            return 1
        release = catalogue.build_release(cat, args.release, args.repo, args.generated)
    except catalogue.CatalogueError as ex:
        catalogue.say(str(ex))
        return 1
    for path in write_release(release, args.out, args.schema0_out):
        print(f"{path} ({path.stat().st_size} bytes)")
    print(f"{len(cat.waters)} lakes, {len(cat.sources)} sources, release {args.release}")
    return 0


if __name__ == "__main__":
    sys.exit(run())
