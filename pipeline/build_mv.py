"""Build the lakes of Mecklenburg-Vorpommern from the LUNG depth areas.

The Landesamt für Umwelt, Naturschutz und Geologie (LUNG MV) publishes the
depth areas ("Tiefenflächen") of about 860 surveyed lakes through its WFS
`wg_gewaesser`, layer `sg_tf`: one polygon per depth band (TIEFE_VON to
TIEFE_BIS, 1, 0.5 or 0.25 m), cut by the LUNG from a TIN of the survey data.
There is no grid, so this script

1. downloads the layer once (EPSG:25833) and splits it into one small file
   per lake under cache/de_mv/lakes/ (--prepare; the layer is 450 MB),
2. rasterises the bands of one lake at 2.5 m (5 m for very large lakes) and
   interpolates the depth between the band edges (build_bb.interpolate); the
   deepest band reaches its TIEFE_BIS,
3. fetches the 2 km DGM1 tiles of the LAiV MV around the lake, stores them
   deflate-compressed, and reads the water level as the most common 0.1 m
   bin of DGM1 over the lake (lidar sees the water surface),
4. writes lake bed elevation = water level - depth as a GeoTIFF and runs
   build_water.py with the DGM1 tiles as shore terrain,
5. writes a level file with "method": "published" for make_manifest.py.

    python pipeline/build_mv.py --release dev-mv --prepare          # once
    python pipeline/build_mv.py --release dev-mv --list
    python pipeline/build_mv.py --release dev-mv                    # every lake
    python pipeline/build_mv.py --release dev-mv --shard 0/6        # one of six
    python pipeline/build_mv.py --release dev-mv de-mv-schaalsee

The lake data is CC BY-SA 3.0 (share-alike), unlike the rest of the pack: see
docs/pipeline.md, "Germany: Mecklenburg-Vorpommern".
"""

from __future__ import annotations

import argparse
import json
import math
import os
import subprocess
import sys
import urllib.error
import zipfile
from pathlib import Path

import numpy as np
import rasterio
import rasterio.errors
from rasterio.crs import CRS
from rasterio.features import rasterize
from rasterio.transform import from_origin
from rasterio.warp import transform_bounds

from build_bb import (
    GRID_ALIGN, LEVEL_BIN_M, MIN_MODE_SHARE, dgm_samples, download, interpolate, publish_file, slug, write_grid,
)
from fetch_swisstopo import sha256_of
from outlines import MIN_AREA_M2

HERE = Path(__file__).resolve().parent
CONFIG = json.loads((HERE / "waters_de_mv.json").read_text("utf-8"))
SURVEY = CONFIG["survey"]
SRC_CRS = CRS.from_user_input(SURVEY["crs"])

GRID_M = 2.5  # divides the 25 m lake mask and the 10 m outline grid
COARSE_GRID_M = 5.0  # for lakes whose 2.5 m grid would exceed MAX_CELLS
MAX_CELLS = 40_000_000
MAX_ZOOM = 16
SHORE_PAD_M = 1100.0  # DGM1 tiles fetched around the lake (shore ring 1 km)
TILE_M = 2000
NODATA = -9999.0


# --- survey ------------------------------------------------------------------


def wfs_url(layer: str) -> str:
    return (
        f"{SURVEY['wfsUrl']}?service=WFS&version=1.1.0&request=GetFeature&typeName={layer}"
        f"&srsName={SURVEY['crs']}&outputFormat=application/vnd.geo%2Bjson"
    )


def fetch_layer(layer: str, target: Path) -> None:
    if target.exists():
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    print(f"{layer}: downloading from the LUNG WFS", flush=True)
    download(wfs_url(layer), target)


def ring_area(ring: list) -> float:
    a = np.asarray(ring, dtype="float64")
    return abs(float(np.dot(a[:-1, 0], a[1:, 1]) - np.dot(a[1:, 0], a[:-1, 1]))) / 2


def geometry_area(geom: dict) -> float:
    total = 0.0
    polygons = [geom["coordinates"]] if geom["type"] == "Polygon" else geom["coordinates"]
    for poly in polygons:
        total += ring_area(poly[0]) - sum(ring_area(r) for r in poly[1:])
    return total


def prepare(cache: Path) -> None:
    """Split the depth-area layer into one small JSON file per lake."""
    lakes = cache / "lakes"
    done = lakes / ".done"  # written only after every lake file exists
    if done.exists():
        return
    layer = cache / "sg_tf_25833.geojson"
    fetch_layer("sg_tf", layer)
    fetch_layer("sg_tmax", cache / "sg_tmax_25833.geojson")
    lakes.mkdir(parents=True, exist_ok=True)
    data = json.loads(layer.read_text("utf-8"))
    groups: dict[str, dict] = {}
    for f in data["features"]:
        p, g = f["properties"], f["geometry"]
        if not g or not g.get("coordinates") or p.get("SEE_SP") is None or p.get("TIEFE_VON") is None or p.get("TIEFE_BIS") is None:
            continue
        lake = groups.setdefault(
            str(p["SEE_SP"]),
            {"seeSp": str(p["SEE_SP"]), "seeLawa": p.get("SEE_LAWA"), "name": p.get("SEE_GN") or f"see-{p['SEE_SP']}", "bands": []},
        )
        lake["bands"].append({"von": float(p["TIEFE_VON"]), "bis": float(p["TIEFE_BIS"]), "geometry": g})
    del data
    tmax = {}
    for f in json.loads((cache / "sg_tmax_25833.geojson").read_text("utf-8"))["features"]:
        if f["properties"].get("max_tiefe") is not None:
            tmax[str(f["properties"]["see_sp"])] = float(f["properties"]["max_tiefe"])
    index = []
    for key, lake in sorted(groups.items()):
        lake["maxDepthM"] = max(b["bis"] for b in lake["bands"])
        lake["surveyMaxDepthM"] = tmax.get(key)
        lake["areaM2"] = sum(geometry_area(b["geometry"]) for b in lake["bands"])
        (lakes / f"{key}.json").write_text(json.dumps(lake), "utf-8")
        index.append({k: v for k, v in lake.items() if k != "bands"})
    (lakes / "index.json").write_text(json.dumps(index, ensure_ascii=False, indent=1), "utf-8")
    done.touch()
    print(f"{len(index)} lakes split into {lakes}", flush=True)


def read_index(cache: Path) -> dict[str, dict]:
    """Lakes of the layer: id -> index entry. Repeated names get the lake key."""
    entries = json.loads((cache / "lakes" / "index.json").read_text("utf-8"))
    count: dict[str, int] = {}
    for e in entries:
        count[slug(e["name"])] = count.get(slug(e["name"]), 0) + 1
    lakes = {}
    for e in entries:
        base = "de-mv-" + slug(e["name"])
        lake_id = base if count[slug(e["name"])] == 1 else f"{base}-{e['seeSp']}"
        if lake_id in lakes:
            raise SystemExit(f"two lakes map to the id {lake_id}")
        lakes[lake_id] = e
    return lakes


# --- depth grid --------------------------------------------------------------


def depth_grid(lake: dict):
    """Depth grid (m, NaN outside), transform, band levels, cell size."""
    xs, ys = [], []

    def walk(c):
        if isinstance(c[0], (int, float)):
            xs.append(c[0])
            ys.append(c[1])
        else:
            for item in c:
                walk(item)

    for b in lake["bands"]:
        walk(b["geometry"]["coordinates"])
    levels = sorted({round(b["von"], 3) for b in lake["bands"]})
    levels.append(round(max(b["bis"] for b in lake["bands"]), 3))  # the deepest band ends here
    index = {d: i for i, d in enumerate(levels[:-1])}
    res = GRID_M
    for res in (GRID_M, COARSE_GRID_M):
        pad = 4 * res
        left = math.floor((min(xs) - pad) / res) * res
        top = math.ceil((max(ys) + pad) / res) * res
        w = int(math.ceil((max(xs) + pad - left) / res))
        h = int(math.ceil((top - (min(ys) - pad)) / res))
        if w * h <= MAX_CELLS:
            break
    cells = round(GRID_ALIGN * GRID_M / res)  # keep the grid a multiple of 50 m
    w += -w % cells
    h += -h % cells
    transform = from_origin(left, top, res, res)
    shapes = [(b["geometry"], index[round(b["von"], 3)]) for b in sorted(lake["bands"], key=lambda b: b["von"])]
    bands = rasterize(shapes, out_shape=(h, w), transform=transform, fill=-1, dtype="int16")
    depth = interpolate(bands, levels, res, full_pit_band=len(levels) - 2)
    return depth, transform, levels, res


# --- shore terrain -----------------------------------------------------------


def fetch_dgm(bounds, cache: Path) -> list[Path]:
    """DGM1 tiles (2 km, named by UTM km) around bounds, as deflate GeoTIFFs
    with CRS EPSG:25833. Tiles outside Mecklenburg-Vorpommern do not exist (404)."""
    left, bottom, right, top = bounds
    raw, tifs = cache / "raw", cache / "tif"
    raw.mkdir(parents=True, exist_ok=True)
    tifs.mkdir(parents=True, exist_ok=True)
    out = []
    pad = SHORE_PAD_M
    for e in range(int((left - pad) // TILE_M) * 2, int((right + pad) // TILE_M) * 2 + 1, 2):
        for n in range(int((bottom - pad) // TILE_M) * 2, int((top + pad) // TILE_M) * 2 + 1, 2):
            name = f"dgm1_33_{e}_{n}_2"
            tif, missing = tifs / f"{name}.tif", tifs / f"{name}.missing"
            if tif.exists():
                out.append(tif)
                continue
            if missing.exists():
                continue
            src = raw / f"{name}.{os.getpid()}.raw.tif"
            try:
                download(SURVEY["dgmTileUrl"].format(name=name), src)
            except urllib.error.HTTPError as ex:
                if ex.code == 404:
                    missing.touch()
                    continue
                raise
            with rasterio.open(src) as ds:
                profile = ds.profile
                data = ds.read()
            src.unlink(missing_ok=True)
            data[~np.isfinite(data) | (data < -500)] = NODATA  # fill values of the publisher
            profile.update(crs=SRC_CRS, nodata=NODATA, compress="deflate", predictor=3, tiled=True,
                           blockxsize=256, blockysize=256, driver="GTiff")
            partial = tif.with_name(f"{tif.stem}.{os.getpid()}.part.tif")
            with rasterio.open(partial, "w", **profile) as dst:
                dst.write(data)
            publish_file(partial, tif)
            out.append(tif)
    return out


# --- water level -------------------------------------------------------------


def lake_level(grid_zip: Path, tiles: list[Path]) -> tuple[float, float]:
    """Water level from DGM1 over the lake and the share of cells within 0.1 m of it.

    The DGM1 of Mecklenburg-Vorpommern models a lake as one exact height
    (Breiter Luzin: 99 % of the cells at 84.20 m). Fixed 0.1 m bins, as in
    build_bb.dgm_level, would split such a peak when it lies on a bin edge
    (share 0.53 at 84.25 m), so a 0.1 m window slides over 0.01 m bins; the
    level is the median of the cells in the best window.
    """
    v = dgm_samples(grid_zip, tiles).astype("float64")  # float32 sums would drop cells at the first edge
    if v.size == 0:
        return math.nan, 0.0
    fine = 0.01
    lo = math.floor(v.min() / fine) * fine - fine
    width = int(round(LEVEL_BIN_M / fine))
    edges = lo + fine * np.arange(int(math.ceil((v.max() - lo) / fine)) + width + 2)
    hist = np.histogram(v, bins=edges)[0]
    window = np.convolve(hist, np.ones(width, dtype=int), mode="valid")
    i = int(window.argmax())
    inside = v[(v >= edges[i]) & (v < edges[i + width])]
    return round(float(np.median(inside)), 2), float(window[i]) / v.size


# --- one lake ----------------------------------------------------------------


def build_lake(lake_id: str, entry: dict, cache: Path, out: Path, source_sha: str) -> None:
    lake = json.loads((cache / "lakes" / f"{entry['seeSp']}.json").read_text("utf-8"))
    depth, transform, levels, res = depth_grid(lake)
    grids = cache / "grids"
    grids.mkdir(parents=True, exist_ok=True)
    tif, grid_zip = grids / f"{lake_id}.tif", grids / f"{lake_id}.zip"
    h, w = depth.shape
    bounds = (transform.c, transform.f - h * res, transform.c + w * res, transform.f)
    tiles = fetch_dgm(bounds, cache / "dgm")

    # Depth first at level 0 to find the water level, then as elevation.
    write_grid(tif, np.where(np.isnan(depth), NODATA, -depth).astype("float32"), transform)
    with zipfile.ZipFile(grid_zip, "w", zipfile.ZIP_STORED) as zf:
        zf.write(tif, tif.name)
    level, share = lake_level(grid_zip, tiles)
    if not share >= MIN_MODE_SHARE:
        print(f"{lake_id}: no clear DGM1 level ({level}, share {share:.3f}, {len(tiles)} tiles), skipped", flush=True)
        grid_zip.unlink()
        tif.unlink()
        return
    write_grid(tif, np.where(np.isnan(depth), NODATA, level - depth).astype("float32"), transform)
    with zipfile.ZipFile(grid_zip, "w", zipfile.ZIP_STORED) as zf:
        zf.write(tif, tif.name)
    tif.unlink()

    # build_water.py reads every *.tif of a folder: link this lake's tiles.
    shore = cache / "shore" / lake_id
    shore.mkdir(parents=True, exist_ok=True)
    for old in shore.glob("*.tif"):
        old.unlink()
    for t in tiles:
        os.link(t, shore / t.name)
    attribution = "; ".join(
        s["attribution"] for s in CONFIG["sources"] if s["id"] in (SURVEY["sourceId"], SURVEY["shoreSourceId"])
    )
    cmd = [
        sys.executable, str(HERE / "build_water.py"), str(grid_zip),
        "--name", lake_id, "--out", str(out), "--crs", SURVEY["crs"],
        "--max-zoom", str(MAX_ZOOM), "--attribution", attribution,
    ]
    if tiles:
        cmd += ["--shore", str(shore)]
    subprocess.run(cmd, check=True)

    steps = np.diff(levels)
    survey = dict(SURVEY["bedSurvey"], contourIntervalM=float(steps.max()))
    info = {
        "id": lake_id,
        "name": lake["name"],
        "country": "DE",
        "sourceId": SURVEY["sourceId"],
        "bbox": [round(v, 5) for v in transform_bounds(SRC_CRS, CRS.from_epsg(4326), *bounds)],
        "waterLevelM": level,
        "waterLevelMethod": "dgm1-over-lake-mask",
        "modeShare": round(share, 3),
        "maxDepthM": levels[-1],
        "surveyMaxDepthM": entry.get("surveyMaxDepthM"),
        "seeSp": entry["seeSp"],
        "seeLawa": entry.get("seeLawa"),
        "sourceDatetime": SURVEY["sourceDatetime"],
        "bedSurvey": survey,
        "method": "published",
        "href": SURVEY["url"],
        "sourceSha256": source_sha,
        "gridZip": grid_zip.as_posix(),
        "crs": SURVEY["crs"],
    }
    if tiles:
        info["shoreSourceId"] = SURVEY["shoreSourceId"]
    (out / f"{lake_id}-level.json").write_text(json.dumps(info, indent=2, ensure_ascii=False), "utf-8")
    print(f"{lake_id}: level {level} m (share {share:.3f}), depth {levels[-1]} m, {len(tiles)} shore tiles", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("lakes", nargs="*", help="lake ids (de-mv-<name>); default all")
    parser.add_argument("--release", required=True)
    parser.add_argument("--cache", type=Path, default=Path("cache/de_mv"))
    parser.add_argument("--min-depth", type=float, default=0.0, help="skip lakes shallower than this (m)")
    parser.add_argument("--prepare", action="store_true", help="download the layer, split it per lake, exit")
    parser.add_argument("--list", action="store_true", help="list the lakes and exit")
    parser.add_argument(
        "--shard", default="0/1", help="i/n: build only every n-th lake starting at i, to run n processes in parallel"
    )
    args = parser.parse_args()

    if args.prepare or not (args.cache / "lakes" / ".done").exists():
        if not args.prepare and args.shard != "0/1":
            raise SystemExit("run --prepare once before starting shards")
        prepare(args.cache)
        if args.prepare:
            return
    lakes = read_index(args.cache)
    if args.list:
        for lake_id, e in sorted(lakes.items()):
            print(f"{lake_id}\t{e['name']}\t{e['maxDepthM']:g} m\t{e['areaM2'] / 1e6:.2f} km2")
        return
    unknown = set(args.lakes) - set(lakes)
    if unknown:
        raise SystemExit(f"unknown lakes: {sorted(unknown)} (see --list)")

    out = Path("build") / args.release
    out.mkdir(parents=True, exist_ok=True)
    source_sha = sha256_of(args.cache / "sg_tf_25833.geojson")
    shard, shards = (int(v) for v in args.shard.split("/"))
    if shards < 1 or not 0 <= shard < shards:
        raise SystemExit(f"--shard {args.shard}: expected i/n with 0 <= i < n")
    for index, (lake_id, e) in enumerate(sorted(lakes.items())):
        if index % shards != shard:
            continue
        if args.lakes and lake_id not in args.lakes:
            continue
        if e["maxDepthM"] < args.min_depth:
            continue
        if e["areaM2"] < MIN_AREA_M2:
            # outlines.py drops areas under MIN_AREA_M2 and could not draw it.
            print(f"{lake_id}: {e['areaM2']:.0f} m2, below {MIN_AREA_M2:.0f} m2, skipped", flush=True)
            continue
        if (out / f"{lake_id}.pmtiles").exists() and (out / f"{lake_id}-level.json").exists():
            print(f"{lake_id}: built")
            continue
        try:
            build_lake(lake_id, e, args.cache, out, source_sha)
        except (OSError, ValueError, LookupError, MemoryError, subprocess.CalledProcessError, rasterio.errors.RasterioError) as error:
            # One bad lake must not stop a shard that runs for hours; rerun resumes.
            print(f"{lake_id}: FAILED {type(error).__name__}: {error}", flush=True)


if __name__ == "__main__":
    main()
