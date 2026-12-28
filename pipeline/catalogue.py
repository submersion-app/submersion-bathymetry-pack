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
from dataclasses import dataclass, field
from pathlib import Path

REPOSITORY = "submersion-app/submersion-bathymetry-pack"
ROOT = Path(__file__).resolve().parent.parent / "catalogue"
SOURCES_FILE = "sources.json"
WATERS_DIR = "waters"
OUTLINES_DIR = "outlines"

# Fields a lake's catalogue file holds that the manifest leaves out.
CATALOGUE_ONLY = ("contentSha256", "build")

WATER_ID = re.compile(r"^[a-z]{2}(-[a-z0-9]+)+$")

# Archive stores: pre-releases that hold archives and are never edited once
# published. The first three predate this scheme and take no more files;
# every later upload is a store of its own, tagged store-<something>.
LEGACY_STORES = ("v0", "v0-b", "v0-c")
STORE_TAG = re.compile(r"^store-[a-z0-9]+([.-][a-z0-9]+)*$")

# Dated releases: 2026.12.28, then 2026.12.28.2, 2026.12.28.3 on the same day.
DATED_TAG = re.compile(r"^(\d{4})\.(\d{2})\.(\d{2})(?:\.([2-9]|[1-9]\d+))?$")

ASSET_URL = re.compile(r"^https://github\.com/([^/?#]+/[^/?#]+)/releases/download/([^/?#]+)/([^/?#]+)$")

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
    return tag in LEGACY_STORES or bool(STORE_TAG.match(tag))


def is_dated(tag: str) -> bool:
    match = DATED_TAG.match(tag)
    if not match:
        return False
    try:
        datetime.date(int(match[1]), int(match[2]), int(match[3]))
    except ValueError:
        return False
    return True


def generated_for(tag: str) -> str:
    """The date a dated tag names, as the manifest writes it (2026-12-28)."""
    if not is_dated(tag):
        raise CatalogueError(f"{tag} is not a dated release tag (YYYY.MM.DD or YYYY.MM.DD.N)")
    return tag[:10].replace(".", "-")


def release_asset_url(repository: str, tag: str, name: str) -> str:
    return "/".join(("https://github.com", repository, "releases", "download", tag, name))


def parse_asset_url(url: str) -> tuple[str, str, str] | None:
    """(repository, tag, file name) of a release asset URL, or None."""
    match = ASSET_URL.match(url) if isinstance(url, str) else None
    return (match[1], match[2], match[3]) if match else None


# Files


def water_path(root: Path, water_id: str) -> Path:
    return Path(root) / WATERS_DIR / f"{water_id}.json"


def outline_path(root: Path, water_id: str) -> Path:
    return Path(root) / OUTLINES_DIR / f"{water_id}.geojson"


def _read_json(path: Path):
    try:
        return json.loads(path.read_text("utf-8"))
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
    if not isinstance(water_id, str) or not WATER_ID.match(water_id):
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


def load(root: Path = ROOT) -> Catalogue:
    root = Path(root)
    sources = _read_json(root / SOURCES_FILE)
    waters = {p.stem: _read_json(p) for p in sorted((root / WATERS_DIR).glob("*.json"))}
    outlines = {p.stem: _read_json(p) for p in sorted((root / OUTLINES_DIR).glob("*.geojson"))}
    return Catalogue(sources=sources, waters=waters, outlines=outlines)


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
    if generated is None:
        if not is_dated(tag):
            raise CatalogueError(f"{tag} is not a dated tag, so generated (YYYY-MM-DD) has to be given")
        generated = generated_for(tag)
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


def split(manifest: dict, outlines: dict, root: Path) -> None:
    """Writes the catalogue from a published manifest and its outlines file."""
    root = Path(root)
    if any((root / WATERS_DIR).glob("*.json")) or any((root / OUTLINES_DIR).glob("*.geojson")):
        raise CatalogueError(f"{root} already holds lakes; the split only writes the first content")
    features = {}
    for feature in outlines["features"]:
        features[_require_id(feature.get("id"))] = feature
    ids = [_require_id(water.get("id")) for water in manifest["waters"]]
    if len(set(ids)) != len(ids):
        raise CatalogueError("the manifest lists a lake id twice")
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
    published = {w["id"]: w for w in manifest["waters"]}
    mine = {key: manifest_entry(entry) for key, entry in catalogue.waters.items()}
    for water_id in sorted(set(published) | set(mine)):
        if water_id not in mine:
            problems.append(f"{water_id}: in the manifest, not in the catalogue")
        elif water_id not in published:
            problems.append(f"{water_id}: in the catalogue, not in the manifest")
        elif mine[water_id] != published[water_id]:
            problems.append(f"{water_id}: the entry differs")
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
