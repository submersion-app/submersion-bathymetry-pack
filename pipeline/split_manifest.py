"""Write the catalogue's first content from a published manifest.

Splits a manifest and its outlines file into catalogue/sources.json, one
catalogue/waters/<id>.json and one catalogue/outlines/<id>.geojson per lake,
then reads the catalogue back and compares what it assembles to with the two
originals. It stops with an error if anything was lost or changed.

This ran once, on the manifest of release v0 and outlines-r7.geojson. It
refuses a catalogue that already holds lakes.

With --compare it writes nothing: it compares the catalogue as it is with a
published manifest and outlines file, and fails if a lake, a source or an
outline differs. Run it before the first dated release, to be sure nothing
was published at v0 after the split.

    python pipeline/split_manifest.py
    python pipeline/split_manifest.py --manifest manifest.json --outlines outlines-r7.geojson
    python pipeline/split_manifest.py --compare
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import sys
import urllib.request
from pathlib import Path

import catalogue

USER_AGENT = "submersion-bathymetry-pack"


def read(source: str) -> bytes:
    """A path or an https URL, read whole."""
    if not source.startswith(("http://", "https://")):
        return Path(source).read_bytes()
    request = urllib.request.Request(source, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=120) as response:
        return response.read()


def read_json(source: str, name: str, lists: tuple[str, ...]) -> tuple[bytes, dict]:
    """A published file, as bytes and as JSON: an object that holds these
    lists of objects with an id. name says which file it should be."""
    try:
        raw = read(source)
        data = json.loads(raw)
    except (OSError, ValueError, http.client.HTTPException) as ex:  # URLError is an OSError
        raise catalogue.CatalogueError(f"{source} cannot be read: {ex}") from ex
    for key in lists:
        items = data.get(key) if isinstance(data, dict) else None
        if not isinstance(items, list) or not all(isinstance(i, dict) and "id" in i for i in items):
            raise catalogue.CatalogueError(f"{source} is not {name}: it has no list of {key}")
    return raw, data


def compare(raw_manifest: bytes, manifest: dict, outlines: dict, cat: catalogue.Catalogue) -> int:
    """Says whether the catalogue holds exactly what is published."""
    problems = catalogue.round_trip_differences(manifest, outlines, cat)
    if problems:
        print(f"the catalogue differs from the published manifest in {len(problems)} places:")
        print("\n".join(f"  {p}" for p in problems[:50]))
        return 1
    print(
        f"same content: {len(manifest['waters'])} lakes, {len(manifest['sources'])} sources and "
        f"{len(outlines['features'])} outlines, each equal to the published one"
    )
    rebuilt = catalogue.as_published(cat, manifest)
    if rebuilt == raw_manifest:
        print(
            "put back in the published order, the catalogue gives the published manifest byte for byte "
            f"(sha256 {hashlib.sha256(rebuilt).hexdigest()})"
        )
    else:
        print("the published manifest is written in another form (spacing or number format), so its bytes are not compared")
    return 0


def run(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--manifest",
        default=catalogue.release_asset_url(catalogue.REPOSITORY, "v0", catalogue.MANIFEST_NAME),
        help="path or URL of the published manifest (default: the manifest of release v0)",
    )
    parser.add_argument("--outlines", help="path or URL of its outlines file (default: the one the manifest names)")
    parser.add_argument("--catalogue", type=Path, default=catalogue.ROOT)
    parser.add_argument("--compare", action="store_true", help="write nothing; compare the catalogue with the published files")
    args = parser.parse_args(argv)

    try:
        raw_manifest, manifest = read_json(args.manifest, "a pack manifest", ("sources", "waters"))
        try:
            outlines_url, stated = manifest["outlines"]["url"], manifest["outlines"]["sha256"]
        except (KeyError, TypeError) as ex:
            raise catalogue.CatalogueError(f"{args.manifest} names no outlines file") from ex
        raw_outlines, outlines = read_json(args.outlines or outlines_url, "an outlines file", ("features",))
        if hashlib.sha256(raw_outlines).hexdigest() != stated:
            print("the outlines file does not have the checksum the manifest states; nothing written")
            return 1
        if args.compare:
            return compare(raw_manifest, manifest, outlines, catalogue.load(args.catalogue))
        catalogue.split(manifest, outlines, args.catalogue)
        problems = catalogue.round_trip_differences(manifest, outlines, catalogue.load(args.catalogue))
    except catalogue.CatalogueError as ex:
        catalogue.say(str(ex))
        return 1
    print(f"{len(manifest['waters'])} lakes, {len(manifest['sources'])} sources -> {args.catalogue}")
    if problems:
        print(f"read back, the catalogue differs from the originals in {len(problems)} places:")
        print("\n".join(f"  {p}" for p in problems[:50]))
        return 1
    print("read back and compared with the originals: nothing lost or changed")
    return 0


if __name__ == "__main__":
    sys.exit(run())
