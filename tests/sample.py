"""A small manifest and outlines file shaped like the published ones."""

from __future__ import annotations

import copy
from pathlib import Path

import catalogue

REPO = "submersion-app/submersion-bathymetry-pack"
BASE = f"https://github.com/{REPO}/releases/download"

SOURCES = [
    {
        "id": "swissbathy3d",
        "name": "swissBATHY3D",
        "attribution": "© swisstopo",
        "license": "Open Government Data (OGD), free use with attribution",
        "licenseUrl": "https://www.swisstopo.admin.ch/en/terms-of-use-free-geodata-and-geoservices",
        "url": "https://www.swisstopo.admin.ch/en/height-model-swissbathy3d",
    },
    {
        "id": "swissalti3d",
        "name": "swissALTI3D",
        "attribution": "© swisstopo",
        "license": "Open Government Data (OGD), free use with attribution",
        "licenseUrl": "https://www.swisstopo.admin.ch/en/terms-of-use-free-geodata-and-geoservices",
        "url": "https://www.swisstopo.admin.ch/en/height-model-swissalti3d",
    },
    {
        "id": "nve-dybdekart",
        "name": "NVE Dybdekart",
        "attribution": "Inneholder data under NLOD tilgjengeliggjort av NVE, modified",
        "license": "NLOD 1.0",
        "licenseUrl": "https://data.norge.no/nlod/no/1.0",
        "url": "https://kartkatalog.geonorge.no/metadata/9285f93e-d6d7-498c-a289-35700d795fc1",
    },
]

# Deliberately not sorted by id, and with the two key orders the live
# manifest has, so the tests see what the split has to keep.
WATERS = [
    {
        "id": "no-zzz-vatnet",
        "name": "Zzz-vatnet",
        "country": "NO",
        "sourceId": "nve-dybdekart",
        "bbox": [10.1, 60.1, 10.2, 60.2],
        "waterLevelM": 120.0,
        "bedSurvey": {"method": "depth contours", "interpolated": True, "contourIntervalM": 2.5},
        "sourceDatetime": "",
        "minZoom": 10,
        "maxZoom": 15,
        "asset": {"url": f"{BASE}/v0-c/no-zzz-vatnet-r1.pmtiles", "size": 2000, "sha256": "b" * 64},
    },
    {
        "id": "ch-aegerisee",
        "name": "Ägerisee",
        "country": "CH",
        "sourceId": "swissbathy3d",
        "shoreSourceId": "swissalti3d",
        "bbox": [8.58778, 47.10168, 8.64396, 47.13842],
        "waterLevelM": 724.1,
        "sourceDatetime": "2015-01-01T00:00:00Z",
        "minZoom": 10,
        "maxZoom": 17,
        "asset": {"url": f"{BASE}/v0/ch-aegerisee-r3.pmtiles", "size": 16131349, "sha256": "a" * 64},
    },
    {
        "id": "ch-rotsee",
        "name": "Rotsee",
        "country": "CH",
        "sourceId": "swissbathy3d",
        "shoreSourceId": "swissalti3d",
        "bbox": [8.30, 47.06, 8.33, 47.08],
        "waterLevelM": 419.25,
        "sourceDatetime": "2014-01-01T00:00:00Z",
        "minZoom": 10,
        "maxZoom": 17,
        "asset": {"url": f"{BASE}/v0/ch-rotsee-r3.pmtiles", "size": 5166942, "sha256": "c" * 64},
    },
]


def square(west: float, south: float, east: float, north: float) -> list:
    return [[[[west, south], [east, south], [east, north], [west, north], [west, south]]]]


def manifest() -> dict:
    return {
        "schemaVersion": 0,
        "release": "v0",
        "generated": "2026-12-22",
        "prototype": True,
        "outlines": {"url": f"{BASE}/v0/outlines-r7.geojson", "size": 123, "sha256": "d" * 64},
        "sources": copy.deepcopy(SOURCES),
        "waters": copy.deepcopy(WATERS),
    }


def outlines() -> dict:
    features = []
    for water in (WATERS[2], WATERS[0], WATERS[1]):  # another order again
        west, south, east, north = water["bbox"]
        features.append(
            {
                "type": "Feature",
                "id": water["id"],
                "properties": {"name": water["name"]},
                "geometry": {"type": "MultiPolygon", "coordinates": square(west, south, east, north)},
            }
        )
    return {"type": "FeatureCollection", "features": features}


def split_into(root: Path) -> catalogue.Catalogue:
    """A catalogue on disk made from the sample, as split_manifest.py makes it."""
    catalogue.split(manifest(), outlines(), root)
    return catalogue.load(root)


def checked_into(root: Path) -> catalogue.Catalogue:
    """The same, with a content checksum for every lake, as the checker asks."""
    cat = split_into(root)
    for number, entry in enumerate(cat.waters.values()):
        entry["contentSha256"] = f"{number:064x}"
        catalogue.write_water(root, entry)
    return cat
