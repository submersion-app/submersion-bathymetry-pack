"""Check the catalogue: nothing is released unless this passes.

Without the network it checks the catalogue against itself and against
docs/manifest.schema.json:

- the manifest it assembles to is valid, in both published forms;
- every lake: file named after its id, id starts with its country, a sane
  bounding box, zoom range and water level, sources that exist, a content
  checksum;
- every source: a complete credit with https links, used by a lake;
- every archive: a release asset of this repository, in an archive store,
  named <id>-r<revision>.pmtiles, under 2 GiB, named by one lake only;
- every outline: one per lake, a MultiPolygon of closed rings inside the
  lake's bounding box, with the lake's name;
- the two assembled files: no larger than the app reads.

With --network it also asks GitHub's release API whether every archive is
where the catalogue says, with the stated size and SHA-256. That downloads
no archive: the API reports a checksum for every asset. It needs the GitHub
CLI (gh) and only reads.

    python pipeline/check_catalogue.py
    python pipeline/check_catalogue.py --network
"""

from __future__ import annotations

import argparse
import datetime
import json
import math
import re
import sys
from pathlib import Path

from jsonschema import Draft202012Validator

import catalogue
from catalogue import Catalogue
from github_releases import GitHub, GitHubError

SCHEMA_PATH = Path(__file__).resolve().parent.parent / "docs" / "manifest.schema.json"

SHA256 = re.compile(r"[0-9a-f]{64}")
# Control characters (a line break is one) and halves of a character.
UNUSABLE = re.compile("[\x00-\x1f\x7f-\x9f\ud800-\udfff]")
MAX_ASSET_BYTES = 2 * (1 << 30)  # GitHub refuses a release asset of 2 GiB or more
APP_MAX_BYTES = 32 * 1024 * 1024  # the app refuses a manifest or an outlines file over this
MAX_BBOX_DEGREES = 5.0  # no lake of the pack comes near; catches swapped or mistyped corners
WATER_LEVEL_RANGE_M = (-500.0, 9000.0)
# An outline is rounded to 1e-5 degrees on its own, so it can leave the
# bounding box by a rounding step; anything beyond this is a real mismatch.
OUTLINE_TOLERANCE_DEGREES = 0.001
PLACEHOLDER_TAG = "2000.01.01"  # the checks do not depend on the release


def load_schema() -> dict:
    return json.loads(SCHEMA_PATH.read_text("utf-8"))


def _number(value) -> bool:
    """A finite number. A whole number of any size is one."""
    if isinstance(value, bool):
        return False
    return isinstance(value, int) or (isinstance(value, float) and math.isfinite(value))


def _unusable(value, path: str = "") -> list[str]:
    """What the schema lets through and the app cannot use, with its place.

    NaN and Infinity: Python reads and writes both, but they are not JSON.
    Control characters: in Python a pattern's $ also matches before a line
    break at the end, so a checksum that ends in one fits the schema here
    and makes the app reject the whole manifest. Half a character (a lone
    surrogate) cannot be written as UTF-8."""
    if isinstance(value, float) and not math.isfinite(value):
        return [f"{path} is not a finite number (NaN and Infinity are not JSON)"]
    if isinstance(value, str) and UNUSABLE.search(value):
        return [f"{path} holds a line break, another control character or half a character: {value!a}"]
    if isinstance(value, dict):
        return [p for key, item in value.items() for p in _unusable(item, f"{path}/{key}" if path else str(key))]
    if isinstance(value, list):
        return [p for index, item in enumerate(value) for p in _unusable(item, f"{path}/{index}" if path else str(index))]
    return []


def _real_time(text: str) -> bool:
    """Whether a date and time in the schema's form exists."""
    try:
        datetime.datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return False
    return True


def _encloses_area(ring: list) -> bool:
    """Whether a ring has three points that are not on one line. The app
    applies the same rule and leaves out a ring that has not."""
    first = ring[0]
    second = next((p for p in ring if p != first), None)
    if second is None:
        return False
    abx, aby = second[0] - first[0], second[1] - first[1]
    for point in ring:
        apx, apy = point[0] - first[0], point[1] - first[1]
        # Compared with the lengths, so a rounding step is not a turn.
        if abs(abx * apy - aby * apx) > 1e-9 * math.hypot(abx, aby) * math.hypot(apx, apy):
            return True
    return False


def _whole(value) -> bool:
    """Written as a whole number. 10.0 is not: the app reads these fields
    as integers and rejects the whole manifest for a decimal point."""
    return isinstance(value, int) and not isinstance(value, bool)


def _schema_problems(manifest: dict, validator: Draft202012Validator, form: str, keys: list[str]) -> tuple[list[str], set[str]]:
    """Schema errors as readable lines, and the lakes (by file name) they
    are in. keys names the file of each water, in the manifest's order."""
    problems, bad = [], set()
    for error in sorted(validator.iter_errors(manifest), key=lambda e: list(map(str, e.absolute_path))):
        path = list(error.absolute_path)
        where = "manifest"
        if len(path) >= 2 and path[0] == "waters" and isinstance(path[1], int):
            where = keys[path[1]]
            bad.add(where)
            path = path[2:]
        elif len(path) >= 2 and path[0] == "sources" and isinstance(path[1], int):
            source = manifest["sources"][path[1]]
            where = f"source {source.get('id', path[1])}" if isinstance(source, dict) else f"source {path[1]}"
            path = path[2:]
        field = "/".join(map(str, path))
        problems.append(f"{where}: {field + ': ' if field else ''}{error.message}{form}")
    return problems, bad


def _check_sources(cat: Catalogue) -> list[str]:
    problems = []
    seen: set[str] = set()
    for source in cat.sources:
        source_id = source.get("id") if isinstance(source, dict) else None
        if isinstance(source_id, str):
            if source_id in seen:
                problems.append(f"source {source_id}: listed twice")
            seen.add(source_id)
    used = set()
    for entry in cat.waters.values():
        if isinstance(entry, dict):
            used |= {entry.get(key) for key in ("sourceId", "shoreSourceId") if isinstance(entry.get(key), str)}
    for source_id in sorted(seen - used):
        problems.append(f"source {source_id}: no lake uses it")
    return problems


def _check_water(key: str, entry: dict, source_ids: set[str], repository: str, require_content_checksum: bool) -> list[str]:
    """Rules the schema cannot express, for a lake that passed the schema."""
    problems = []

    def problem(text: str) -> None:
        problems.append(f"{key}: {text}")

    if not entry["id"].startswith(entry["country"].lower() + "-"):
        problem(f"id does not start with its country ({entry['country'].lower()}-)")

    west, south, east, north = entry["bbox"]
    if not all(_number(v) for v in entry["bbox"]):
        problem("bbox holds a value that is not a finite number")
    elif west < -180 or east > 180 or south < -90 or north > 90:
        problem(f"bbox {entry['bbox']} is outside the globe")
    elif west >= east:
        problem(f"bbox {entry['bbox']}: west is not left of east")
    elif south >= north:
        problem(f"bbox {entry['bbox']}: south is not below north")
    elif east - west > MAX_BBOX_DEGREES or north - south > MAX_BBOX_DEGREES:
        problem(f"bbox {entry['bbox']} is wider or taller than {MAX_BBOX_DEGREES:g} degrees")

    low, high = WATER_LEVEL_RANGE_M
    if not _number(entry["waterLevelM"]) or not low <= entry["waterLevelM"] <= high:
        problem(f"waterLevelM {entry['waterLevelM']} is not between {low:g} and {high:g} m")
    if entry["sourceDatetime"] and not _real_time(entry["sourceDatetime"]):
        problem(f"sourceDatetime {entry['sourceDatetime']} does not exist")
    for field in ("minZoom", "maxZoom"):
        if not _whole(entry[field]):
            problem(f"{field} is written as {entry[field]!r}; it must be a whole number without a decimal point")
    if entry["minZoom"] > entry["maxZoom"]:
        problem("minZoom is above maxZoom")
    for field in ("sourceId", "shoreSourceId"):
        if field in entry and entry[field] not in source_ids:
            problem(f"{field} {entry[field]!r} is not in the sources")

    asset = entry["asset"]
    parsed = catalogue.parse_asset_url(asset["url"])
    if parsed is None or parsed[0] != repository:
        problem(f"{asset['url']} is not a release asset of {repository}")
    else:
        _, tag, name = parsed
        if not catalogue.is_store(tag):
            problem(f"{asset['url']}: {tag} is not an archive store")
        if not re.fullmatch(re.escape(entry["id"]) + r"-r[1-9][0-9]*\.pmtiles", name):
            problem(f"{name} is not named {entry['id']}-r<revision>.pmtiles")
    if not _whole(asset["size"]):
        problem(f"asset size is written as {asset['size']!r}; it must be a whole number without a decimal point")
    if asset["size"] >= MAX_ASSET_BYTES:
        problem(f"archive size {asset['size']} is 2 GiB or more, which a release cannot hold")

    checksum = entry.get("contentSha256")
    if checksum is None:
        if require_content_checksum:
            problem("contentSha256 is missing (pipeline/fill_content_checksums.py writes it)")
    elif not isinstance(checksum, str) or not SHA256.fullmatch(checksum):
        problem("contentSha256 is not 64 lower-case hex digits")
    if "build" in entry and not isinstance(entry["build"], dict):
        problem("build is not an object")
    return problems


def _check_outline(key: str, feature, water: dict | None) -> list[str]:
    def one(text: str) -> list[str]:
        return [f"{key}: {text}"]

    if not isinstance(feature, dict) or feature.get("type") != "Feature":
        return one("outline is not a GeoJSON Feature")
    problems = []
    for name in sorted(set(feature) - {"type", "id", "properties", "geometry"}):
        problems += one(f"outline has the unknown field {name}")
    if feature.get("id") != key:
        problems += one(f"outline id is {feature.get('id')!r}, the file is named {key}")
    if water is not None and feature.get("properties") != {"name": water.get("name")}:
        problems += one("outline name differs from the lake's (properties must be the name only)")
    geometry = feature.get("geometry")
    if not isinstance(geometry, dict) or geometry.get("type") != "MultiPolygon":
        return problems + one("outline geometry is not a MultiPolygon")
    for name in sorted(set(geometry) - {"type", "coordinates"}):
        problems += one(f"outline has the unknown field geometry/{name}")
    polygons = geometry.get("coordinates")
    if not isinstance(polygons, list) or not polygons:
        return problems + one("outline has no polygon")

    bbox = water.get("bbox") if water is not None else None
    # A bbox that is itself wrong is reported with the lake; it is not used here.
    if not (isinstance(bbox, list) and len(bbox) == 4 and all(_number(v) and abs(v) <= 180 for v in bbox)):
        bbox = None
    tolerance = OUTLINE_TOLERANCE_DEGREES
    for polygon in polygons:
        if not isinstance(polygon, list) or not polygon:
            return problems + one("outline has a polygon without a ring")
        for ring in polygon:
            if not isinstance(ring, list) or len(ring) < 4 or ring[0] != ring[-1]:
                return problems + one("outline has a ring that is not closed or has fewer than four points")
            for position in ring:
                if not (isinstance(position, list) and len(position) == 2 and all(_number(v) for v in position)):
                    return problems + one(f"outline has a position that is not two numbers: {position!r}")
                lon, lat = position
                if bbox and not (bbox[0] - tolerance <= lon <= bbox[2] + tolerance and bbox[1] - tolerance <= lat <= bbox[3] + tolerance):
                    return problems + one(f"outline point {position} is outside the lake's bbox {bbox}")
                if abs(lon) > 180 or abs(lat) > 90:
                    return problems + one("outline has a point off the globe")
            if not _encloses_area(ring):
                return problems + one("outline has a ring that encloses no area (its points are on one line); the app leaves it out")
    return problems


def _check_sizes(cat: Catalogue, repository: str) -> list[str]:
    """The files a release would hold, against what the app reads."""
    try:
        release = catalogue.build_release(cat, PLACEHOLDER_TAG, repository)
        # The version 0 form is the longer one of the two manifests.
        manifest = catalogue.manifest_bytes(catalogue.schema0(release.manifest))
    except (catalogue.CatalogueError, ValueError) as ex:
        return [f"the catalogue cannot be assembled: {ex}"]
    return [
        f"{name} would have {len(data)} bytes; the app reads {APP_MAX_BYTES} at most and refuses the pack beyond that"
        for name, data in ((catalogue.MANIFEST_NAME, manifest), (catalogue.OUTLINES_NAME, release.outlines_bytes))
        if len(data) > APP_MAX_BYTES
    ]


def check(cat: Catalogue, repository: str = catalogue.REPOSITORY, require_content_checksum: bool = True) -> list[str]:
    """Every problem of the catalogue that can be found without the network."""
    problems: list[str] = []
    if not isinstance(cat.sources, list) or not all(isinstance(s, dict) for s in cat.sources):
        return ["sources.json is not a list of sources"]
    not_objects = [key for key, entry in cat.waters.items() if not isinstance(entry, dict)]
    if not_objects:
        return [f"{key}: the file does not hold a JSON object" for key in not_objects]

    for key, entry in cat.waters.items():
        if entry.get("id") != key:
            problems.append(f"{key}: the file is named {key} but its id is {entry.get('id')!r}")

    # The schema, on what would be published. The manifest is put together
    # here without writing it out, so a value that cannot be written (NaN)
    # is reported below and does not stop the check. Both forms hold the
    # same waters, so the version 0 form only adds what is wrong at the top.
    validator = Draft202012Validator(load_schema())
    keys = sorted(cat.waters)
    manifest = {
        "schemaVersion": 1,
        "release": PLACEHOLDER_TAG,
        "generated": catalogue.generated_for(PLACEHOLDER_TAG),
        "outlines": {
            "url": catalogue.release_asset_url(repository, PLACEHOLDER_TAG, catalogue.OUTLINES_NAME),
            "size": 1,
            "sha256": "0" * 64,
        },
        "sources": cat.sources,
        "waters": [catalogue.manifest_entry(cat.waters[key]) for key in keys],
    }
    schema_problems, bad = _schema_problems(manifest, validator, "", keys)
    problems += schema_problems
    mirror_problems, _ = _schema_problems(catalogue.schema0(manifest), validator, " (schema version 0 form)", keys)
    problems += [p for p in mirror_problems if p.startswith("manifest:")]

    for index, source in enumerate(cat.sources):
        for text in _unusable(source):
            problems.append(f"source {ascii(source.get('id', index)).strip(chr(39))}: {text}")
    for key in keys:
        for text in _unusable(cat.waters[key]):
            problems.append(f"{key}: {text}")
            bad.add(key)

    problems += _check_sources(cat)
    source_ids = {s.get("id") for s in cat.sources if isinstance(s.get("id"), str)}
    by_url: dict[str, list[str]] = {}
    for key, entry in cat.waters.items():
        if key in bad:
            continue  # its errors are listed; the rules below assume the shape
        problems += _check_water(key, entry, source_ids, repository, require_content_checksum)
        by_url.setdefault(entry["asset"]["url"], []).append(key)
    for url, keys in by_url.items():
        if len(keys) > 1:
            problems.append(f"{' and '.join(sorted(keys))}: name the same archive, {url}")

    for key in sorted(set(cat.waters) | set(cat.outlines)):
        if key not in cat.outlines:
            problems.append(f"{key}: no outline (catalogue/outlines/{key}.geojson)")
        elif key not in cat.waters:
            problems.append(f"{key}: an outline without a lake")
        else:
            problems += _check_outline(key, cat.outlines[key], cat.waters[key])
    if not problems:
        problems += _check_sizes(cat, repository)
    return problems


def check_published(cat: Catalogue, github, repository: str = catalogue.REPOSITORY) -> list[str]:
    """Compares every archive with what GitHub's release API reports for the
    store it is in: present, same size, same SHA-256. Reads only."""
    problems: list[str] = []
    by_store: dict[str, list[tuple[str, str, dict]]] = {}
    for key, entry in sorted(cat.waters.items()):
        asset = entry.get("asset") if isinstance(entry, dict) else None
        parsed = catalogue.parse_asset_url(asset.get("url")) if isinstance(asset, dict) else None
        if parsed is None or parsed[0] != repository:
            continue  # check() reports it
        by_store.setdefault(parsed[1], []).append((key, parsed[2], asset))
    for tag in sorted(by_store):
        release = github.release(tag)
        if release is None:
            problems.append(f"store {tag}: no such release in {repository} ({len(by_store[tag])} lakes name it)")
            continue
        if release.get("draft"):
            problems.append(f"store {tag}: is a draft, so its archives cannot be downloaded")
        if not release.get("prerelease"):
            problems.append(f"store {tag}: is not a pre-release (a store must never become Latest)")
        assets = release["assets"]
        for key, name, asset in by_store[tag]:
            remote = assets.get(name)
            if remote is None:
                problems.append(f"{key}: {name} is not in store {tag}")
                continue
            if remote.get("size") != asset.get("size"):
                problems.append(f"{key}: size is {remote.get('size')} in store {tag}, the catalogue states {asset.get('size')}")
            digest = remote.get("digest")
            if not digest:
                problems.append(f"{key}: GitHub reports no checksum for {name} in store {tag}")
            elif digest != f"sha256:{asset.get('sha256')}":
                problems.append(f"{key}: sha256 is {digest.removeprefix('sha256:')} in store {tag}, the catalogue states {asset.get('sha256')}")
    return problems


def run(argv: list[str] | None = None, github=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--catalogue", type=Path, default=catalogue.ROOT)
    parser.add_argument("--repo", default=catalogue.REPOSITORY, help="owner/name of the repository that holds the releases")
    parser.add_argument("--network", action="store_true", help="also compare every archive with GitHub's release API")
    args = parser.parse_args(argv)
    try:
        cat = catalogue.load(args.catalogue)
        problems = check(cat, args.repo)
        compared = ""
        if args.network:
            problems += check_published(cat, github or GitHub(args.repo), args.repo)
            compared = f", {len(cat.waters)} archives compared with the release API"
    except (catalogue.CatalogueError, GitHubError) as ex:
        catalogue.say(str(ex))
        return 1
    for line in problems:
        catalogue.say(line)
    count = f"{len(problems)} problem{'' if len(problems) == 1 else 's'}" if problems else "no problems"
    print(f"{len(cat.waters)} lakes, {len(cat.sources)} sources{compared}: {count}")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(run())
