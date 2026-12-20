"""Write manifest.json for a release folder and stage its assets for upload.

Reads every build/<release>/ch-<lake>.pmtiles with its ch-<lake>-level.json
(and the waters of other publishers that build_at.py wrote, see below),
recomputes the water level with the current water_level.py unless the level
file already records that method, hard-links each archive as
build/<release>/upload/<id>-r<revision>.pmtiles, and writes
build/<release>/upload/manifest.json in the format of docs/format.md. With
build/<release>/outlines.geojson present (outlines.py), it is staged as
outlines-r<revision>.geojson and linked from the manifest.

Revisions are per file. The previously published manifest (--previous,
default <base-url>/manifest.json) is read: a water whose archive has the same
SHA-256 keeps its file name, so publish.py uploads nothing for it; a changed
archive gets the next revision of that water only; a new water starts at r1.
The app caches tiles by URL, so changed bytes must never reuse a name.

    python pipeline/make_manifest.py --release v0 \\
        --base-url https://github.com/submersion-app/submersion-bathymetry-pack/releases/download/v0
"""

from __future__ import annotations

import argparse
import json
import os
import re
import urllib.error
import urllib.request
from datetime import date
from pathlib import Path

from pmtiles.reader import MmapSource, Reader
from rasterio.crs import CRS
from rasterio.warp import transform_bounds

from fetch_swissalti3d import lake_bounds_lv95
from fetch_swisstopo import sha256_of
from water_level import water_level

# Level files written with this method are reused; others are recomputed.
LEVEL_METHOD = "swissalti3d-over-lake-mask-v2"

HERE = Path(__file__).resolve().parent

NAMES = {
    "aegerisee": "Ägerisee",
    "baldeggersee": "Baldeggersee",
    "bielersee": "Bielersee",
    "bodensee": "Bodensee",
    "brienzersee": "Brienzersee",
    "hallwilersee": "Hallwilersee",
    "lacdejoux": "Lac de Joux",
    "lacleman": "Lac Léman",
    "lacneuchatel": "Lac de Neuchâtel",
    "lagomaggiore": "Lago Maggiore",
    "lungernsee": "Lungerersee",
    "murtensee": "Murtensee",
    "rotsee": "Rotsee",
    "sarnersee": "Sarnersee",
    "sempachersee": "Sempachersee",
    "silsersee": "Silsersee",
    "silvaplanersee": "Silvaplanersee",
    "thunersee": "Thunersee",
    "vierwaldstaettersee": "Vierwaldstättersee",
    "walensee": "Walensee",
    "zuerichsee": "Zürichsee",
    "zugersee": "Zugersee",
}

SOURCES = [
    {
        "id": "swissbathy3d",
        "name": "swissBATHY3D",
        "attribution": "© swisstopo",
        "license": "Open Government Data (OGD), free use with attribution",
        "url": "https://www.swisstopo.admin.ch/en/height-model-swissbathy3d",
    },
    {
        "id": "swissalti3d",
        "name": "swissALTI3D",
        "attribution": "© swisstopo",
        "license": "Open Government Data (OGD), free use with attribution",
        "url": "https://www.swisstopo.admin.ch/en/height-model-swissalti3d",
    },
]


REVISION = re.compile(r"-r(\d+)\.(?:pmtiles|geojson)$")
OUTLINES_KEY = "outlines"


def load_previous(source: str | None, base_url: str) -> dict | None:
    """The manifest the new one replaces: a path, a URL, or "none"."""
    source = source or f"{base_url.rstrip('/')}/manifest.json"
    if source == "none":
        return None
    if not source.startswith(("http://", "https://")):
        return json.loads(Path(source).read_text("utf-8"))
    try:
        with urllib.request.urlopen(source, timeout=60) as r:
            return json.load(r)
    except urllib.error.HTTPError as ex:
        if ex.code == 404:
            return None
        raise
    except urllib.error.URLError:
        return None


class Stager:
    """Stages files under per-file revisions (see the module docstring)."""

    def __init__(self, upload: Path, base_url: str, previous: dict | None):
        self.upload, self.base_url = upload, base_url.rstrip("/")
        self.previous: dict[str, tuple[str, str]] = {}
        for w in (previous or {}).get("waters", []):
            self.previous[w["id"]] = (w["asset"]["url"].rsplit("/", 1)[-1], w["asset"]["sha256"])
        if previous and "outlines" in previous:
            o = previous["outlines"]
            self.previous[OUTLINES_KEY] = (o["url"].rsplit("/", 1)[-1], o["sha256"])
        self.staged: set[str] = set()
        self.counts = {"unchanged": 0, "changed": 0, "new": 0}

    def stage(self, key: str, path: Path, stem: str, suffix: str) -> dict:
        sha = sha256_of(path)
        old = self.previous.get(key)
        if old and old[1] == sha:
            name, state = old[0], "unchanged"
        else:
            m = REVISION.search(old[0]) if old else None
            name = f"{stem}-r{int(m[1]) + 1 if m else 1}{suffix}"
            state = "changed" if old else "new"
        self.counts[state] += 1
        staged = self.upload / name
        if staged.exists():
            staged.unlink()
        os.link(path, staged)
        self.staged.add(name)
        return {"url": f"{self.base_url}/{name}", "size": path.stat().st_size, "sha256": sha}

    def clean(self) -> None:
        """Drops files of earlier staging runs that this manifest does not list."""
        for f in [*self.upload.glob("*.pmtiles"), *self.upload.glob("*.geojson")]:
            if f.name not in self.staged:
                f.unlink()


def header_of(path: Path) -> dict:
    with path.open("rb") as f:
        return Reader(MmapSource(f)).header()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--release", required=True)
    parser.add_argument("--base-url", required=True)
    parser.add_argument(
        "--previous",
        help="published manifest to compare with: path, URL or 'none' (default: <base-url>/manifest.json)",
    )
    parser.add_argument("--cache", type=Path, default=Path("cache"))
    args = parser.parse_args()

    folder = Path("build") / args.release
    upload = folder / "upload"
    upload.mkdir(exist_ok=True)
    previous = load_previous(args.previous, args.base_url)
    if previous is None:
        print("no previous manifest: every water starts at r1")
    stager = Stager(upload, args.base_url, previous)
    waters = []
    for pm in sorted(folder.glob("ch-*.pmtiles")):
        name = pm.stem  # ch-<lake>
        lake = name.removeprefix("ch-")
        level_file = folder / f"{name}-level.json"
        if not level_file.exists():
            print(f"{lake}: no level file, still building? skipped")
            continue
        info = json.loads(level_file.read_text())
        lake_zip = next(args.cache.glob(f"swissbathy3d_{lake}_*.zip"))
        shore = sorted((args.cache / "swissalti3d" / lake).glob("*.tif"))
        if info.get("method") == LEVEL_METHOD:
            level = {k: info[k] for k in ("waterLevelM", "bedTopM", "modeShare")}
        else:
            level = water_level(lake_zip, shore)
            info.update(level, method=LEVEL_METHOD)
            level_file.write_text(json.dumps(info, indent=2))
        if level["modeShare"] < 0.5:
            print(f"WARNING {lake}: weak water level peak {level}")

        h = header_of(pm)
        asset = stager.stage(name, pm, name, ".pmtiles")
        waters.append(
            {
                "id": name,
                "name": NAMES.get(lake, lake),
                "country": "CH",
                "sourceId": "swissbathy3d",
                "shoreSourceId": "swissalti3d",
                # The lake bed extent; the archive also holds a shore ring.
                "bbox": [
                    round(v, 5)
                    for v in transform_bounds(
                        CRS.from_epsg(2056), CRS.from_epsg(4326), *lake_bounds_lv95(lake_zip)
                    )
                ],
                "waterLevelM": level["waterLevelM"],
                "sourceDatetime": info.get("sourceDatetime", ""),
                "minZoom": h["min_zoom"],
                "maxZoom": h["max_zoom"],
                "asset": asset,
            }
        )
        print(f"{lake}: {level['waterLevelM']} m, {pm.stat().st_size / 1e6:.1f} MB", flush=True)

    # Waters from other publishers (build_at.py): their level file carries
    # everything the manifest needs, including the publisher's water level.
    sources = list(SOURCES)
    extra = {"sources": []}
    for config in ("waters_at.json", "waters_donau.json", "waters_de_bb.json"):
        extra["sources"] += json.loads((HERE / config).read_text("utf-8"))["sources"]
    for level_file in sorted(folder.glob("*-level.json")):
        info = json.loads(level_file.read_text("utf-8"))
        if info.get("method") != "published":
            continue
        pm = folder / f"{info['id']}.pmtiles"
        if not pm.exists():
            continue
        h = header_of(pm)
        asset = stager.stage(info["id"], pm, info["id"], ".pmtiles")
        entry = {
            k: info[k] for k in ("id", "name", "country", "sourceId", "bbox", "waterLevelM")
        }
        # Rivers (build_donau.py): heights relative to a flattened mean water
        # level, not absolute. Apps that only read depths can ignore it.
        if "elevationReference" in info:
            entry["elevationReference"] = info["elevationReference"]
        # Brandenburg (build_bb.py): shore terrain of another source, and a
        # lake bed interpolated from sparse soundings (see docs/format.md).
        for key in ("shoreSourceId", "bedSurvey"):
            if key in info:
                entry[key] = info[key]
        entry.update(
            sourceDatetime=info.get("sourceDatetime", ""),
            minZoom=h["min_zoom"],
            maxZoom=h["max_zoom"],
            asset=asset,
        )
        waters.append(entry)
        for source_id in (info["sourceId"], info.get("shoreSourceId")):
            source = next((s for s in extra["sources"] if s["id"] == source_id), None)
            if source and source not in sources:
                sources.append(source)
        print(f"{info['id']}: {info['waterLevelM']} m (published), {pm.stat().st_size / 1e6:.1f} MB")

    manifest = {
        "schemaVersion": 0,
        "release": args.release,
        "generated": date.today().isoformat(),
        "prototype": True,
    }
    # Lake outlines (outlines.py), staged like the archives.
    outlines = folder / "outlines.geojson"
    if outlines.exists():
        listed = {w["id"] for w in waters}
        ids = {f["id"] for f in json.loads(outlines.read_text("utf-8"))["features"]}
        if listed - ids:
            raise SystemExit(f"outlines.geojson lacks {sorted(listed - ids)}; rerun outlines.py")
        manifest["outlines"] = stager.stage(OUTLINES_KEY, outlines, "outlines", ".geojson")
    manifest["sources"] = sources
    manifest["waters"] = waters
    (upload / "manifest.json").write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    stager.clean()
    c = stager.counts
    print(f"{len(waters)} waters -> {upload / 'manifest.json'}")
    print(f"files: {c['unchanged']} unchanged (not uploaded again), {c['changed']} changed, {c['new']} new")


if __name__ == "__main__":
    main()
