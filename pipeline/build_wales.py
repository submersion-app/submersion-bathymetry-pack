"""Build Welsh lakes from the NRW lake bathymetry ("Welsh Lakes Bathymetry Data").

NRW, UKCEH and UCL collated depth surveys of 74 Welsh lakes into depth-band
polygons of 0.5 m (Open Government Licence), served on DataMapWales (WFS,
EPSG:27700, field depth_interval like "(0.5,1]"). Per lake this script

1. rasterises the bands (2.5 m grid) and interpolates between their edges
   with build_bb.interpolate, as for the Brandenburg depth bands,
2. downloads the Welsh Government LiDAR DTM tiles (1 km, 1 m, OGL) within
   reach of the 1 km shore ring, listed in the DataMapWales tile catalogue,
3. takes the water level from the DTM over the lake (most common 0.1 m bin,
   build_bb.dgm_level) and builds with the tiles as shore terrain.

    python pipeline/build_wales.py --release v0 --list
    python pipeline/build_wales.py --release v0
    python pipeline/build_wales.py --release v0 32640   # one lake (lakes_id)
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import subprocess
import sys
import urllib.parse
import urllib.request
import zipfile
from collections import defaultdict
from pathlib import Path

import numpy as np
import rasterio
import rasterio.errors
from rasterio.crs import CRS
from rasterio.features import rasterize
from rasterio.transform import from_origin
from rasterio.warp import transform_bounds
from scipy.ndimage import binary_erosion, binary_fill_holes, distance_transform_edt, label

from build_bb import LEVEL_BIN_M, MIN_MODE_SHARE, interpolate
from outlines import MIN_AREA_M2, outline
from soundings import download, slug

HERE = Path(__file__).resolve().parent
CONFIG = json.loads((HERE / "waters_wales.json").read_text("utf-8"))
SURVEY = CONFIG["survey"]
SRC_CRS = CRS.from_user_input(SURVEY["crs"])
GRID_M = 2.5
GRID_ALIGN = 20  # cells; 50 m, a multiple of the 25 m lake mask and the 10 m outline grid
MAX_ZOOM = 16
SHORE_PAD_M = 1100.0
NODATA = -9999.0
LEVEL_INSET = 8  # cells (20 m) kept off the shore when reading the water level
LEVEL_TOLERANCE_M = 0.5
LEVEL_MIN_SHARE = 0.6
COARSE_CELL_M = 10.0  # bands cut from a raster coarser than this have a stepped shore
COARSE_MIN_DEPTH_M = 10.0  # such a lake is kept only when it is at least this deep
INTERVAL = re.compile(r"^\(\s*([0-9.]+)\s*,\s*([0-9.]+)\s*\]$")


def wfs(params: dict) -> dict:
    url = SURVEY["wfs"] + "?" + urllib.parse.urlencode(
        {"service": "WFS", "version": "2.0.0", "request": "GetFeature", "outputFormat": "application/json",
         "srsName": "EPSG:27700", **params})
    with urllib.request.urlopen(url, timeout=300) as r:
        return json.load(r)


def cached(path: Path, fetch):
    if path.exists():
        try:
            return json.loads(path.read_text("utf-8"))
        except ValueError:
            path.unlink()
    answer = fetch()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(answer), "utf-8")
    tmp.replace(path)
    return answer


def read_bands(cache: Path) -> dict[int, dict]:
    """lakes_id -> {name, bands: [(geometry, shallow edge depth)]}."""
    def fetch_all():
        # About 1'300 polygons: one request, checked against the server's count.
        answer = wfs({"typeNames": SURVEY["bandLayer"], "count": "100000"})
        if answer.get("numberMatched") not in (None, "unknown") and int(answer["numberMatched"]) != len(answer["features"]):
            raise SystemExit(f"bands: {len(answer['features'])} of {answer['numberMatched']} features returned")
        return answer
    data = cached(cache / "bands.json", fetch_all)
    lakes: dict[int, dict] = {}
    bad = 0
    for f in data["features"]:
        p = f["properties"]
        m = INTERVAL.match(str(p.get("depth_interval") or ""))
        if not m or not f.get("geometry"):
            bad += 1
            continue
        lake = lakes.setdefault(int(p["lakes_id"]), {"name": (p.get("lake_name") or "").strip(), "bands": []})
        lake["bands"].append((f["geometry"], float(m.group(1)), float(m.group(2))))
    if bad:
        print(f"bands: {bad} features without a readable depth_interval or geometry dropped")
    return lakes


def band_cell_m(bands) -> float:
    """Cell size of the raster the bands were cut from: the shortest edge of
    their (always axis-parallel) outlines."""
    edges = []
    for g, _, _ in bands:
        polys = g["coordinates"] if g["type"] == "MultiPolygon" else [g["coordinates"]]
        for poly in polys:
            for ring in poly:
                d = np.abs(np.diff(np.asarray(ring)[:, :2], axis=0))
                edges.append(np.maximum(d[:, 0], d[:, 1]))
    e = np.concatenate(edges) if edges else np.array([0.0])
    e = e[e > 0.01]
    return float(e.min()) if e.size else 0.0


def grid_around(geoms):
    xs, ys = [], []
    for g in geoms:
        polys = g["coordinates"] if g["type"] == "MultiPolygon" else [g["coordinates"]]
        for poly in polys:
            for ring in poly:
                a = np.asarray(ring)
                xs += [a[:, 0].min(), a[:, 0].max()]
                ys += [a[:, 1].min(), a[:, 1].max()]
    pad = 4 * GRID_M
    left = math.floor((min(xs) - pad) / GRID_M) * GRID_M
    top = math.ceil((max(ys) + pad) / GRID_M) * GRID_M
    w = int(math.ceil((max(xs) + pad - left) / GRID_M))
    h = int(math.ceil((top - (min(ys) - pad)) / GRID_M))
    w += -w % GRID_ALIGN
    h += -h % GRID_ALIGN
    return from_origin(left, top, GRID_M, GRID_M), (h, w)


def fill_gaps(raster: np.ndarray) -> int:
    """Holes inside the bands that are not islands: a band missing from the
    data (Cwellyn has no band starting at 5, 7 or 9.5 m) leaves a ring
    without polygon, which interpolate() would treat as land. A hole is an
    island when it touches the shallowest band; any other hole takes the
    band of its nearest band cell. Returns the number of cells filled."""
    water = raster >= 0
    holes = binary_fill_holes(water) & ~water
    parts, n = label(holes)
    if not n:
        return 0
    near_shore = np.zeros(n + 1, dtype=bool)
    ring = binary_fill_holes(water) & ~holes  # band cells; mark holes next to band 0
    shallow = ring & (raster == 0)
    h, w = raster.shape
    for dy, dx in ((-1, 0), (1, 0), (0, -1), (0, 1)):
        src = parts[max(0, -dy) : h - max(0, dy), max(0, -dx) : w - max(0, dx)]
        nb = shallow[max(0, dy) : h - max(0, -dy), max(0, dx) : w - max(0, -dx)]
        near_shore[src[(src > 0) & nb]] = True
    fill = holes & ~near_shore[parts]
    if not fill.any():
        return 0
    _, (ri, ci) = distance_transform_edt(~water, return_indices=True)
    raster[fill] = raster[ri[fill], ci[fill]]
    return int(fill.sum())


def depth_grid(bands):
    levels = sorted({lo for _, lo, _ in bands})
    # The outline is the shore: when the shallowest band does not start at
    # 0 m (24 lakes), it starts there anyway, or the bed would begin with a
    # wall as high as that band's upper edge.
    if levels[0] > 0:
        bands = [(g, 0.0 if lo == levels[0] else lo, hi) for g, lo, hi in bands]
        levels[0] = 0.0
    index = {d: i for i, d in enumerate(levels)}
    transform, shape = grid_around([g for g, _, _ in bands])
    # Shallow bands first, so a deeper band drawn over a shared edge wins.
    raster = rasterize([(g, index[lo]) for g, lo, _ in sorted(bands, key=lambda b: b[1])],
                       out_shape=shape, transform=transform, fill=-1, dtype="int16")
    filled = fill_gaps(raster)
    if filled:
        print(f"  {filled * GRID_M**2 / 1e4:.2f} ha of missing bands filled from their neighbours", flush=True)
    depth = interpolate(raster, levels, GRID_M)
    # The deepest band's pit stops at its own lower edge (the survey's maximum).
    deepest = max(hi for _, _, hi in bands)
    return np.minimum(depth, np.float32(deepest)), transform, shape, levels


def dtm_level(lake: np.ndarray, transform, tiles: list[Path]) -> tuple[float, float, str]:
    """Water level from the LiDAR DTM over the lake, 20 m off the shore: the
    most common 0.1 m bin when it holds MIN_MODE_SHARE (as for Brandenburg),
    else the median when LEVEL_MIN_SHARE lie within LEVEL_TOLERANCE_M of it.
    The Welsh DTM leaves water surfaces unflattened, so many lakes need the
    second rule. Returns (level, share, method); method "none" when neither
    holds."""
    inner = binary_erosion(lake, iterations=LEVEL_INSET)
    r, c = np.nonzero(inner if inner.sum() >= 50 else lake)
    xs = transform.c + (c + 0.5) * GRID_M
    ys = transform.f - (r + 0.5) * GRID_M
    values = []
    for path in tiles:
        with rasterio.open(path) as ds:
            a = ds.read(1)
            col, row = ~ds.transform * (xs, ys)
            col, row = np.floor(col).astype(int), np.floor(row).astype(int)
            ok = (col >= 0) & (row >= 0) & (col < ds.width) & (row < ds.height)
            v = a[row[ok], col[ok]]
            values.append(v[(v > NODATA) & (v < 2000)])
    v = np.concatenate(values) if values else np.array([])
    if v.size < 50:
        return math.nan, 0.0, "none"
    edges = np.arange(math.floor(v.min()), math.ceil(v.max()) + LEVEL_BIN_M, LEVEL_BIN_M)
    hist = np.histogram(v, bins=edges)[0] if len(edges) > 1 else np.array([v.size])
    i = int(hist.argmax())
    share = float(hist[i]) / v.size
    if share >= MIN_MODE_SHARE:
        return round(float(edges[i] + LEVEL_BIN_M / 2), 2), round(share, 3), "dtm-mode-over-lake"
    median = float(np.median(v))
    share = float(np.mean(np.abs(v - median) <= LEVEL_TOLERANCE_M))
    if share >= LEVEL_MIN_SHARE:
        return round(median, 2), round(share, 3), "dtm-median-over-lake"
    return round(median, 2), round(share, 3), "none"


def tiles_for(bounds, cache: Path) -> list[Path]:
    left, bottom, right, top = bounds
    box = (left - SHORE_PAD_M, bottom - SHORE_PAD_M, right + SHORE_PAD_M, top + SHORE_PAD_M)
    key = "_".join(str(int(v)) for v in box)
    found = cached(cache / "tiles" / f"{key}.json", lambda: wfs({
        "typeNames": SURVEY["tileLayer"], "bbox": ",".join(f"{v:.0f}" for v in box) + ",EPSG:27700"}))
    newest: dict[str, tuple[str, str]] = {}
    for f in found["features"]:
        p = f["properties"]
        d = re.match(r"(\d{2})-(\d{2})-(\d{4})", p.get("date") or "")
        stamp = f"{d.group(3)}{d.group(2)}{d.group(1)}" if d else ""
        if p.get("dtm_link") and (p["british_gr"] not in newest or stamp > newest[p["british_gr"]][0]):
            newest[p["british_gr"]] = (stamp, p["dtm_link"])
    paths = []
    for gr, (_, link) in sorted(newest.items()):
        target = cache / "dtm" / link.rsplit("/", 1)[-1]
        if not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            download("https://" + link.split("://")[-1], target)
        paths.append(target)
    return paths


def write_grid_zip(path: Path, values: np.ndarray, transform) -> None:
    tif = path.with_suffix(".tif")
    with rasterio.open(tif, "w", driver="GTiff", width=values.shape[1], height=values.shape[0], count=1,
                       dtype="float32", crs=SRC_CRS, transform=transform, nodata=NODATA,
                       compress="deflate", predictor=3, tiled=True) as ds:
        ds.write(np.where(np.isnan(values), NODATA, values).astype("float32"), 1)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_STORED) as zf:
        zf.write(tif, tif.name)
    tif.unlink()


class Skip(Exception):
    pass


def build_lake(nr: int, lake: dict, lake_id: str, cache: Path, out: Path) -> None:
    depth, transform, shape, levels = depth_grid(lake["bands"])
    if np.isfinite(depth).sum() * GRID_M**2 < MIN_AREA_M2:
        raise Skip("smaller than the outline minimum")
    h, w = shape
    bounds = (transform.c, transform.f - h * GRID_M, transform.c + w * GRID_M, transform.f)
    grids = cache / "grids"
    grids.mkdir(parents=True, exist_ok=True)
    grid_zip = grids / f"{lake_id}.zip"
    write_grid_zip(grid_zip, -depth, transform)
    try:
        tiles = tiles_for(bounds, cache)
    except OSError as error:
        raise Skip(f"DTM tiles failed ({error})") from error
    if not tiles:
        raise Skip("no LiDAR tiles")
    try:
        level, share, level_method = dtm_level(np.isfinite(depth), transform, tiles)
    except (OSError, rasterio.errors.RasterioIOError) as error:
        raise Skip(f"unreadable LiDAR tile ({error})") from error
    if level_method == "none":
        raise Skip(f"no clear DTM water level ({level} m, share {share})")
    write_grid_zip(grid_zip, level - depth, transform)
    try:
        outline(grid_zip, SRC_CRS)
    except SystemExit:
        raise Skip("no outline of 2 ha or more in the grid")
    shore = cache / "shore" / str(nr)
    shore.mkdir(parents=True, exist_ok=True)
    for old in shore.glob("*.tif"):
        old.unlink()
    for t in tiles:
        os.link(t, shore / t.name)
    sources = {s["id"]: s for s in CONFIG["sources"]}
    ids = [SURVEY["sourceId"], SURVEY["shoreSourceId"]]
    subprocess.run(
        [sys.executable, str(HERE / "build_water.py"), str(grid_zip), "--name", lake_id, "--out", str(out),
         "--crs", SURVEY["crs"], "--max-zoom", str(MAX_ZOOM), "--shore", str(shore),
         "--attribution", "; ".join(sources[i]["attribution"] for i in ids)],
        check=True,
    )
    info = {
        "id": lake_id,
        "name": lake["name"] or f"Lake {nr}",
        "country": "GB",
        "sourceId": SURVEY["sourceId"],
        "shoreSourceId": SURVEY["shoreSourceId"],
        "bbox": [round(v, 5) for v in transform_bounds(SRC_CRS, CRS.from_epsg(4326), *bounds)],
        "waterLevelM": level,
        "waterLevelMethod": level_method,
        "waterLevelShare": share,
        "maxDepthM": round(float(np.nanmax(depth)), 1),
        "bands": len(lake["bands"]),
        "lakesId": nr,
        "sourceDatetime": "",
        "bedSurvey": SURVEY["bedSurvey"],
        "method": "published",
        "href": SURVEY["wfs"],
        "gridZip": grid_zip.as_posix(),
        "crs": SURVEY["crs"],
    }
    (out / f"{lake_id}-level.json").write_text(json.dumps(info, indent=2, ensure_ascii=False), "utf-8")
    print(f"{lake_id}: level {level} m (share {share}), depth {info['maxDepthM']} m, {len(tiles)} LiDAR tiles", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("lakes", nargs="*", type=int, help="lakes_id values; default all")
    parser.add_argument("--release", required=True)
    parser.add_argument("--cache", type=Path, default=Path("cache/wales"))
    parser.add_argument("--min-depth", type=float, default=0.0)
    parser.add_argument("--list", action="store_true")
    args = parser.parse_args()
    lakes = read_bands(args.cache)
    out = Path("build") / args.release
    out.mkdir(parents=True, exist_ok=True)
    for nr, lake in sorted(lakes.items()):
        if args.lakes and nr not in args.lakes:
            continue
        deepest = max(hi for _, _, hi in lake["bands"])
        lake_id = f"gb-{slug(lake['name']) or 'lake'}-{nr}"
        if args.list:
            print(f"{nr}\t{lake_id}\t{lake['name']}\t{deepest} m\t{len(lake['bands'])} bands")
            continue
        if not args.lakes and deepest < args.min_depth:
            continue
        cell = band_cell_m(lake["bands"])
        if not args.lakes and cell > COARSE_CELL_M and deepest < COARSE_MIN_DEPTH_M:
            # Cut from a raster of 20 to 60 m and only a few metres deep (Coron
            # is a rectangle): a stepped outline that shows nothing.
            print(f"{lake_id}: bands from a {cell:g} m raster and {deepest:g} m deep, skipped", flush=True)
            continue
        if (out / f"{lake_id}.pmtiles").exists() and (out / f"{lake_id}-level.json").exists():
            print(f"{lake_id}: built")
            continue
        try:
            build_lake(nr, lake, lake_id, args.cache, out)
        except Skip as reason:
            print(f"{lake_id}: {reason}, skipped", flush=True)


if __name__ == "__main__":
    main()
