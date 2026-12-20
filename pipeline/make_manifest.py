"""Write manifest.json for a release folder and stage its assets for upload.

Reads every build/<release>/ch-<lake>.pmtiles with its ch-<lake>-level.json
(and the waters of other publishers that build_at.py wrote, see below),
recomputes the water level with the current water_level.py unless the level
file already records that method, hard-links each archive as
build/<release>/upload/ch-<lake>-r<revision>.pmtiles, and writes
build/<release>/upload/manifest.json in the format of docs/format.md. With
build/<release>/outlines.geojson present (outlines.py), it is staged as
outlines-r<revision>.geojson and linked from the manifest.

    python pipeline/make_manifest.py --release v0 \\
        --base-url https://github.com/submersion-app/submersion-bathymetry-pack/releases/download/v0
"""

from __future__ import annotations

import argparse
import json
import os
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


def header_of(path: Path) -> dict:
    with path.open("rb") as f:
        return Reader(MmapSource(f)).header()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--release", required=True)
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--revision", type=int, default=1)
    parser.add_argument(
        "--outlines-revision",
        type=int,
        help="revision of the outlines file (default: --revision); bump it alone when waters are added",
    )
    parser.add_argument("--cache", type=Path, default=Path("cache"))
    args = parser.parse_args()

    folder = Path("build") / args.release
    upload = folder / "upload"
    upload.mkdir(exist_ok=True)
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
        asset = f"{name}-r{args.revision}.pmtiles"
        staged = upload / asset
        if staged.exists():
            staged.unlink()
        os.link(pm, staged)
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
                "asset": {
                    "url": f"{args.base_url.rstrip('/')}/{asset}",
                    "size": pm.stat().st_size,
                    "sha256": sha256_of(pm),
                },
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
        asset = f"{info['id']}-r{args.revision}.pmtiles"
        staged = upload / asset
        if staged.exists():
            staged.unlink()
        os.link(pm, staged)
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
            asset={
                "url": f"{args.base_url.rstrip('/')}/{asset}",
                "size": pm.stat().st_size,
                "sha256": sha256_of(pm),
            },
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
        asset = f"outlines-r{args.outlines_revision or args.revision}.geojson"
        staged = upload / asset
        if staged.exists():
            staged.unlink()
        os.link(outlines, staged)
        manifest["outlines"] = {
            "url": f"{args.base_url.rstrip('/')}/{asset}",
            "size": outlines.stat().st_size,
            "sha256": sha256_of(outlines),
        }
    manifest["sources"] = sources
    manifest["waters"] = waters
    (upload / "manifest.json").write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    print(f"{len(waters)} waters -> {upload / 'manifest.json'}")


if __name__ == "__main__":
    main()
