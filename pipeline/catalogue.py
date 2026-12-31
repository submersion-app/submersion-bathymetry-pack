"""The committed catalogue of lakes, and the manifest assembled from it.

The catalogue is the source of truth for what the pack holds:

    catalogue/sources.json             the sources, as the manifest lists them
    catalogue/waters/<id>.json         one lake: its manifest entry, plus
                                       contentSha256 and (later) build
    catalogue/outlines/<id>.geojson    that lake's outline, one GeoJSON Feature

A release is assembled from these files and from nothing else:
build_release() gives manifest.json (schema version 1, waters sorted by id)
and outlines.geojson (features sorted by id). schema0() turns that manifest
into the form older app builds read at v0/manifest.json.

This module reads and writes files and JSON only. It needs no package
beyond Python itself, so the release workflow can use it without the
packages a build needs. The commands are split_manifest.py, assemble.py and
check_catalogue.py.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import re
import sys
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

REPOSITORY = "submersion-app/submersion-bathymetry-pack"
ROOT = Path(__file__).resolve().parent.parent / "catalogue"
SOURCES_FILE = "sources.json"
WATERS_DIR = "waters"
OUTLINES_DIR = "outlines"

# Fields a lake's catalogue file holds that the manifest leaves out.
CATALOGUE_ONLY = ("contentSha256", "build")

# These patterns are used with fullmatch: in Python, $ also matches before a
# line break at the end of the text.
WATER_ID = re.compile(r"[a-z]{2}(-[a-z0-9]+)+")

# Archive stores: pre-releases that hold archives and are never edited once
# published. The first three predate this scheme and take no more files;
# every later upload is a store of its own, tagged store-<something>.
LEGACY_STORES = ("v0", "v0-b", "v0-c")
STORE_TAG = re.compile(r"store-[a-z0-9]+([.-][a-z0-9]+)*")

# Dated releases: 2026.12.28, then 2026.12.28.2, 2026.12.28.3 on the same day.
DATED_TAG = re.compile(r"([0-9]{4})\.([0-9]{2})\.([0-9]{2})(?:\.([2-9]|[1-9][0-9]+))?")

# Any tag a manifest can be assembled for, a trial's too: it is part of a URL.
TAG = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")

ASSET_URL = re.compile(r"https://github\.com/([^/?#\s]+/[^/?#\s]+)/releases/download/([^/?#\s]+)/([^/?#\s]+)")

MANIFEST_NAME = "manifest.json"
OUTLINES_NAME = "outlines.geojson"


class CatalogueError(Exception):
    """The catalogue cannot be read, or what was asked cannot be done with it."""


@dataclass
class Catalogue:
    """The catalogue in memory. Lakes and outlines are keyed by file name
    (without the ending), which the checker requires to be the lake's id."""

    sources: list[dict] = field(default_factory=list)
    waters: dict[str, dict] = field(default_factory=dict)
    outlines: dict[str, dict] = field(default_factory=dict)


@dataclass(frozen=True)
class Release:
    """What a dated release holds: the manifest and the two files' bytes."""

    manifest: dict
    manifest_bytes: bytes
    outlines_bytes: bytes


# Tags and URLs


def is_store(tag: str) -> bool:
    return tag in LEGACY_STORES or bool(STORE_TAG.fullmatch(tag))


def is_dated(tag: str) -> bool:
    match = DATED_TAG.fullmatch(tag)
    if not match:
        return False
    try:
        datetime.date(int(match[1]), int(match[2]), int(match[3]))
    except ValueError:
        return False
    return True


def _is_date(text: str) -> bool:
    try:
        return bool(DATE.fullmatch(text)) and bool(datetime.date.fromisoformat(text))
    except ValueError:
        return False


def generated_for(tag: str) -> str:
    """The date a dated tag names, as the manifest writes it (2026-12-28)."""
    if not is_dated(tag):
        raise CatalogueError(f"{tag} is not a dated release tag (YYYY.MM.DD or YYYY.MM.DD.N)")
    return tag[:10].replace(".", "-")


def release_asset_url(repository: str, tag: str, name: str) -> str:
    return "/".join(("https://github.com", repository, "releases", "download", tag, name))


def parse_asset_url(url: str) -> tuple[str, str, str] | None:
    """(repository, tag, file name) of a release asset URL, or None."""
    match = ASSET_URL.fullmatch(url) if isinstance(url, str) else None
    return (match[1], match[2], match[3]) if match else None


# Files


def water_path(root: Path, water_id: str) -> Path:
    return Path(root) / WATERS_DIR / f"{water_id}.json"


def outline_path(root: Path, water_id: str) -> Path:
    return Path(root) / OUTLINES_DIR / f"{water_id}.geojson"


def _fields(pairs: list[tuple[str, object]]) -> dict:
    """One JSON object. Python would keep the last of two equal fields, and
    a badly merged file would lose a value without a word."""
    fields = {}
    for key, value in pairs:
        if key in fields:
            raise ValueError(f"the field {key!r} is written twice")
        fields[key] = value
    return fields


def _read_json(path: Path):
    try:
        return json.loads(path.read_text("utf-8"), object_pairs_hook=_fields)
    except FileNotFoundError as ex:
        raise CatalogueError(f"{path} is missing") from ex
    except (OSError, ValueError) as ex:
        raise CatalogueError(f"{path} cannot be read: {ex}") from ex


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # Unix line ends on every machine, so a file has the same bytes everywhere.
    with path.open("w", encoding="utf-8", newline="\n") as f:
        f.write(text)


def _dumps(value, **options) -> str:
    """JSON text, or an error: Python would write NaN and Infinity, which
    are not JSON and which the app cannot read."""
    try:
        return json.dumps(value, ensure_ascii=False, allow_nan=False, **options)
    except ValueError as ex:
        raise CatalogueError(f"a value is not a finite number (NaN or Infinity), which JSON cannot hold: {ex}") from ex


def _require_id(water_id) -> str:
    if not isinstance(water_id, str) or not WATER_ID.fullmatch(water_id):
        raise CatalogueError(f"{water_id!r} is not a lake id (two letters, then lower-case words joined by hyphens)")
    return water_id


def write_sources(root: Path, sources: list[dict]) -> None:
    _write_text(Path(root) / SOURCES_FILE, _dumps(sources, indent=2) + "\n")


def write_water(root: Path, entry: dict) -> None:
    """One lake's file: indented, so a change to it is a small diff."""
    path = water_path(root, _require_id(entry.get("id")))
    _write_text(path, _dumps(entry, indent=2) + "\n")


def write_outline(root: Path, feature: dict) -> None:
    """One lake's outline: a single line, its coordinates are not read by eye."""
    path = outline_path(root, _require_id(feature.get("id")))
    _write_text(path, _dumps(feature, separators=(",", ":")) + "\n")


def _files(folder: Path, ending: str) -> list[Path]:
    """The files of a folder, sorted. One with another ending, or a folder,
    is an error: skipped, it would be a lake missing from the release.
    Hidden files (.DS_Store) are left alone."""
    if not folder.is_dir():
        return []
    files = sorted(p for p in folder.iterdir() if not p.name.startswith("."))
    for path in files:
        if path.suffix != ending or not path.is_file():
            raise CatalogueError(f"{path} does not belong there: {folder.name} holds <id>{ending} files only")
    return files


def load(root: Path = ROOT) -> Catalogue:
    root = Path(root)
    sources = _read_json(root / SOURCES_FILE)
    for path in sorted([*root.glob("*.json"), *root.glob("*.geojson")]):
        if path.name != SOURCES_FILE and not path.name.startswith("."):
            raise CatalogueError(f"{path} does not belong there: lakes are in {WATERS_DIR}, outlines in {OUTLINES_DIR}")
    waters = {p.stem: _read_json(p) for p in _files(root / WATERS_DIR, ".json")}
    outlines = {p.stem: _read_json(p) for p in _files(root / OUTLINES_DIR, ".geojson")}
    return Catalogue(sources=sources, waters=waters, outlines=outlines)


# Output


def say(text: str) -> None:
    """Prints with every character escaped that the output cannot hold.
    Output sent to a file or a pipe on Windows is not UTF-8 by default."""
    encoding = sys.stdout.encoding or "utf-8"
    print(text.encode(encoding, "backslashreplace").decode(encoding), flush=True)


# Assembling


def manifest_entry(entry: dict) -> dict:
    """A lake's catalogue file as the manifest lists it."""
    return {key: value for key, value in entry.items() if key not in CATALOGUE_ONLY}


def manifest_bytes(manifest: dict) -> bytes:
    """A manifest as it is published: the same form as v0/manifest.json."""
    return _dumps(manifest).encode("utf-8")


def outlines_bytes(catalogue: Catalogue) -> bytes:
    features = [catalogue.outlines[key] for key in sorted(catalogue.outlines)]
    collection = {"type": "FeatureCollection", "features": features}
    return _dumps(collection, separators=(",", ":")).encode("utf-8")


def build_release(catalogue: Catalogue, tag: str, repository: str = REPOSITORY, generated: str | None = None) -> Release:
    """The manifest (schema version 1) and outlines file of release `tag`.

    Nothing here depends on the clock or the machine: the same catalogue and
    tag give the same bytes. `generated` is the date in the tag; a tag
    without a date (a trial) has to name one."""
    if not TAG.fullmatch(tag):
        raise CatalogueError(f"{tag!r} cannot be a release tag (letters, digits, dots, hyphens and underscores)")
    if generated is None:
        if not is_dated(tag):
            raise CatalogueError(f"{tag} is not a dated tag, so generated (YYYY-MM-DD) has to be given")
        generated = generated_for(tag)
    elif not _is_date(generated):
        raise CatalogueError(f"generated is {generated!r}, not a date (YYYY-MM-DD)")
    outlines = outlines_bytes(catalogue)
    manifest = {
        "schemaVersion": 1,
        "release": tag,
        "generated": generated,
        "outlines": {
            "url": release_asset_url(repository, tag, OUTLINES_NAME),
            "size": len(outlines),
            "sha256": hashlib.sha256(outlines).hexdigest(),
        },
        "sources": catalogue.sources,
        "waters": [manifest_entry(catalogue.waters[key]) for key in sorted(catalogue.waters)],
    }
    return Release(manifest=manifest, manifest_bytes=manifest_bytes(manifest), outlines_bytes=outlines)


def schema0(manifest: dict) -> dict:
    """The same manifest in schema version 0 form, for v0/manifest.json.

    App builds that read that file accept version 0 only, and forget their
    lake coverage on any other. Version 0 is version 1 plus prototype."""
    if manifest.get("schemaVersion") != 1:
        raise CatalogueError("only a schema version 1 manifest can be turned into version 0")
    mirror = {}
    for key, value in manifest.items():
        mirror[key] = 0 if key == "schemaVersion" else value
        if key == "generated":
            mirror["prototype"] = True
    return mirror


# The first content: the live manifest, split


def _repeated(ids: list) -> list:
    """The ids that occur more than once, each named once."""
    return [i for i, count in Counter(ids).items() if count > 1]


def split(manifest: dict, outlines: dict, root: Path) -> None:
    """Writes the catalogue from a published manifest and its outlines file."""
    root = Path(root)
    if any((root / WATERS_DIR).glob("*.json")) or any((root / OUTLINES_DIR).glob("*.geojson")):
        raise CatalogueError(f"{root} already holds lakes; the split only writes the first content")
    features = {_require_id(feature.get("id")): feature for feature in outlines["features"]}
    for water_id in _repeated([feature["id"] for feature in outlines["features"]]):
        raise CatalogueError(f"{water_id}: the outlines file lists it twice")
    ids = [_require_id(water.get("id")) for water in manifest["waters"]]
    for water_id in _repeated(ids):
        raise CatalogueError(f"{water_id}: the manifest lists it twice")
    if set(ids) != set(features):
        odd = sorted(set(ids) ^ set(features))
        raise CatalogueError(f"lakes and outlines do not match: {', '.join(odd[:10])}")
    write_sources(root, manifest["sources"])
    for water in manifest["waters"]:
        write_water(root, water)
        write_outline(root, features[water["id"]])


def as_published(catalogue: Catalogue, published: dict) -> bytes:
    """The catalogue written the way `published` was: its waters in that
    manifest's order and its release, generated and outlines fields, in the
    manifest's own schema version. When the catalogue holds exactly what was
    published, these are the published file's bytes."""
    by_id = {key: manifest_entry(entry) for key, entry in catalogue.waters.items()}
    order = [w.get("id") for w in published["waters"]]
    waters = [by_id[i] for i in order if i in by_id] + [by_id[i] for i in sorted(set(by_id) - set(order))]
    manifest = {}
    for key, value in published.items():
        manifest[key] = {"sources": catalogue.sources, "waters": waters}.get(key, value)
    return manifest_bytes(manifest)


def _same(one, two) -> bool:
    """Equal as published: same values, same types, same key order."""
    return json.dumps(one, ensure_ascii=False) == json.dumps(two, ensure_ascii=False)


def round_trip_differences(manifest: dict, outlines: dict, catalogue: Catalogue) -> list[str]:
    """Compares a published manifest and outlines file with what the
    catalogue assembles to. Empty when nothing was lost or changed.

    The order of waters and features is not compared (a release sorts them
    by id), and neither are release, generated and outlines, which name the
    release. Everything else has to be the same, down to the key order
    inside each lake's entry."""
    problems = []
    if not _same(catalogue.sources, manifest["sources"]):
        problems.append("sources differ from the manifest's")
    for water_id in _repeated([w["id"] for w in manifest["waters"]]):
        problems.append(f"{water_id}: the published manifest lists it twice")
    for water_id in _repeated([f["id"] for f in outlines["features"]]):
        problems.append(f"{water_id}: the published outlines file has its outline twice")
    published = {w["id"]: w for w in manifest["waters"]}
    mine = {key: manifest_entry(entry) for key, entry in catalogue.waters.items()}
    for water_id in sorted(set(published) | set(mine)):
        if water_id not in mine:
            problems.append(f"{water_id}: in the manifest, not in the catalogue")
        elif water_id not in published:
            problems.append(f"{water_id}: in the catalogue, not in the manifest")
        elif mine[water_id] != published[water_id]:
            one, two = mine[water_id], published[water_id]
            fields = sorted(k for k in set(one) | set(two) if k not in one or k not in two or one[k] != two[k])
            problems.append(f"{water_id}: the entry differs in {', '.join(fields)}")
        elif not _same(mine[water_id], published[water_id]):
            problems.append(f"{water_id}: same values, but the key order or a number's form differs")
    features = {f["id"]: f for f in outlines["features"]}
    for water_id in sorted(set(features) | set(catalogue.outlines)):
        if water_id not in catalogue.outlines:
            problems.append(f"{water_id}: outline in the published file, not in the catalogue")
        elif water_id not in features:
            problems.append(f"{water_id}: outline in the catalogue, not in the published file")
        elif not _same(catalogue.outlines[water_id], features[water_id]):
            problems.append(f"{water_id}: the outline differs")
    return problems
