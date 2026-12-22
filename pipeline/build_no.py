"""Build Norwegian lakes from the NVE depth maps ("Innsjødatabase, Dybdekart").

The NVE publishes depth maps of 686 lakes (NLOD) as depth contours and a few
spot depths, digitised from surveys between about 1900 and 2020 (hand lead,
echo sounder), through its ArcGIS REST service; 159 exist only as scanned
paper maps and are left out. Per lake this script

1. reads the lake polygon with its islands (layer Innsjodatabase) and the
   depth contours (layer DybdeKurve) in EPSG:25833, cached under cache/no,
2. cuts the lake surface along the contours into bands and interpolates
   between neighbouring contours (build_bb.interpolate, as for the
   Brandenburg depth bands), the shore at depth 0,
3. reads the Kartverket DTM (1 m, CC BY 4.0) around the lake in 1 km chunks
   over WCS, takes the water level from it over the lake (the most common
   0.1 m bin, as for Brandenburg) and uses the chunks as shore terrain,
4. writes lake bed elevation = level - depth and runs build_water.py.

    python pipeline/build_no.py --release v0 --list
    python pipeline/build_no.py --release v0 --min-depth 20
    python pipeline/build_no.py --release v0 118     # one lake (vatnLnr)
"""

from __future__ import annotations

import argparse
import json
import math
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
import rasterio
import rasterio.errors
from rasterio.crs import CRS
from rasterio.enums import MergeAlg
from rasterio.features import rasterize
from rasterio.transform import from_origin
from rasterio.warp import transform_bounds
from scipy.ndimage import binary_dilation, binary_erosion, label

from build_bb import LEVEL_BIN_M, MIN_MODE_SHARE, interpolate
from outlines import MIN_AREA_M2, outline
from soundings import slug

HERE = Path(__file__).resolve().parent
CONFIG = json.loads((HERE / "waters_no.json").read_text("utf-8"))
SURVEY = CONFIG["survey"]
SRC_CRS = CRS.from_user_input(SURVEY["crs"])

GRID_M = 5.0  # contours lie metres to tens of metres apart
GRID_ALIGN = 10  # cells; 50 m, a multiple of the 25 m lake mask and the 10 m outline grid
MAX_ZOOM = 15
PAGE = 2000  # the service's maxRecordCount
CHUNK_M = 1000
DTM_RES_M = 2.0  # z15 shows about 2.4 m per pixel in Norway: 1 m would be four times the download
CHUNK_PX = int(CHUNK_M / DTM_RES_M)
SHORE_M = 1000.0
WORKERS = 3  # per process; two shards run side by side
NODATA = -9999.0
MIN_CONTOURS = 3
BORDER_SHARE = 0.05  # of a region's border cells, for a level to bound it
MAX_DTM_M = 9000.0  # above any Norwegian terrain: a fill value, not a height
LEVEL_INSET = 4  # cells (20 m) kept off the shore when reading the water level
LEVEL_TOLERANCE_M = 0.5  # a water surface from several flights can differ this much
LEVEL_MIN_SHARE = 0.5
LEVEL_SURE_SHARE = 0.6  # below this the DTM level must agree with the NVE height
LEVEL_NVE_TOLERANCE_M = 3.0
SCANNED = "Skannet fra papirkart"


# --- service ---------------------------------------------------------------------


def fetch_json(url: str, attempts: int = 4) -> dict:
    for attempt in range(1, attempts + 1):
        try:
            with urllib.request.urlopen(url, timeout=120) as r:
                answer = json.load(r)
            if "error" in answer:
                raise ValueError(answer["error"])
            return answer
        except (urllib.error.URLError, TimeoutError, OSError, ValueError):
            if attempt == attempts:
                raise
            time.sleep(5 * attempt)
    raise AssertionError("unreachable")


def query(layer: int, where: str, fields: str, geometry: bool) -> list[dict]:
    """All features of a layer matching where (Esri JSON, EPSG:25833), paged."""
    features: list[dict] = []
    while True:
        params = {"where": where, "outFields": fields, "returnGeometry": str(geometry).lower(),
                  "outSR": "25833", "f": "json", "orderByFields": "objectid",
                  "resultOffset": str(len(features)), "resultRecordCount": str(PAGE)}
        page = fetch_json(f"{SURVEY['service']}/{layer}/query?" + urllib.parse.urlencode(params))
        got = page.get("features", [])
        features += got
        # Page on until the service returns nothing more: its real page
        # size may be below PAGE, and a short page is not the last one.
        if not got:
            return features


def cached(path: Path, fetch):
    if path.exists():
        try:
            return json.loads(path.read_text("utf-8"))
        except ValueError:
            path.unlink()  # cut short by an interrupted run: fetch again
    answer = fetch()
    path.parent.mkdir(parents=True, exist_ok=True)
    # Per process: shards that start on a cold cache must not share one temporary file.
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(answer), "utf-8")
    tmp.replace(path)
    return answer


def depth_maps(cache: Path) -> dict[int, dict]:
    rows = cached(cache / "depthmaps.json", lambda: query(
        SURVEY["depthMapLayer"], "1=1",
        "objectid,vatnlnr,innsjonavn,maksdyp_m,oppmaltaar,oppmaltmetode,digitaltprodukt,ekvidistanse_m", False))
    return {r["attributes"]["vatnlnr"]: r["attributes"] for r in rows}


def lake_data(nr: int, cache: Path) -> tuple[list, list, dict]:
    """(lake polygon rings, contours as (paths, depth), lake attributes)."""
    lake = cached(cache / "lakes" / f"{nr}.json", lambda: query(
        SURVEY["lakeLayer"], f"vatnlnr={nr}", "objectid,vatnlnr,navn,hoyde,areal_km2,magasinnr", True))
    contours = cached(cache / "contours" / f"{nr}.json", lambda: query(
        SURVEY["contourLayer"], f"vatnlnr={nr}", "objectid,dybde_m", True))
    # One copy of every ring: a ring listed twice would cancel itself in the
    # even-odd parity of lake_mask().
    seen, rings = set(), []
    for f in lake:
        for ring in (f.get("geometry") or {}).get("rings", []):
            key = tuple(map(tuple, ring))
            if len(ring) >= 4 and key not in seen:
                seen.add(key)
                rings.append(ring)
    lines = []
    for f in contours:
        paths = [p for p in (f.get("geometry") or {}).get("paths", []) if len(p) >= 2]
        if paths and f["attributes"].get("dybde_m") is not None:
            lines.append((paths, float(f["attributes"]["dybde_m"])))
    return rings, lines, (lake[0]["attributes"] if lake else {})


# --- depth grid --------------------------------------------------------------------


def grid_around(rings):
    pts = np.array([p for ring in rings for p in ring])
    pad = 4 * GRID_M
    left = math.floor((pts[:, 0].min() - pad) / GRID_M) * GRID_M
    top = math.ceil((pts[:, 1].max() + pad) / GRID_M) * GRID_M
    w = int(math.ceil((pts[:, 0].max() + pad - left) / GRID_M))
    h = int(math.ceil((top - (pts[:, 1].min() - pad)) / GRID_M))
    w += -w % GRID_ALIGN
    h += -h % GRID_ALIGN
    return from_origin(left, top, GRID_M, GRID_M), (h, w)


def lake_mask(rings, transform, shape) -> np.ndarray:
    """Inside an odd number of rings: outlines and islands, any orientation."""
    count = rasterize([({"type": "Polygon", "coordinates": [r]}, 1) for r in rings],
                      out_shape=shape, transform=transform, fill=0, dtype="int16", merge_alg=MergeAlg.add)
    return (count % 2).astype(bool)


def contour_depth(lines, transform, shape) -> np.ndarray:
    """Depth of the contour through a cell, NaN elsewhere; the deeper wins
    where two cross."""
    out = np.full(shape, np.nan, dtype="float32")
    for d in sorted({d for _, d in lines}):
        geoms = [{"type": "MultiLineString", "coordinates": paths} for paths, dd in lines if dd == d]
        hit = rasterize([(g, 1) for g in geoms], out_shape=shape, transform=transform, fill=0,
                        dtype="uint8", all_touched=True).astype(bool)
        out[hit] = d
    return out


def depth_grid(lake: np.ndarray, contours: np.ndarray) -> tuple[np.ndarray, list[float]]:
    """Bands between the contours, interpolated (build_bb.interpolate).

    The contours cut the lake into regions. A region's band is the depth of
    the shallowest contour (or the shore, depth 0) along its edge: it lies
    between that contour and the next deeper one, or is a pit below it."""
    on_line = lake & np.isfinite(contours)
    regions, n = label(lake & ~on_line)
    levels = sorted({0.0} | {float(d) for d in np.unique(contours[on_line])})
    index = {d: i for i, d in enumerate(levels)}
    # Border cells of every region per level (the shore is level 0), over the
    # four direct neighbours: a contour that only grazes a region diagonally,
    # or crosses its border for a cell or two, must not set its band.
    pairs_region, pairs_level = [], []
    h, w = lake.shape
    for dy, dx in ((-1, 0), (1, 0), (0, -1), (0, 1)):
        src = regions[max(0, -dy) : h - max(0, dy), max(0, -dx) : w - max(0, dx)]
        nb_lake = lake[max(0, dy) : h - max(0, -dy), max(0, dx) : w - max(0, -dx)]
        nb_depth = contours[max(0, dy) : h - max(0, -dy), max(0, dx) : w - max(0, -dx)]
        touch = src > 0
        shore = touch & ~nb_lake
        line = touch & nb_lake & np.isfinite(nb_depth)
        pairs_region += [src[shore], src[line]]
        pairs_level += [np.zeros(int(shore.sum()), dtype=np.int64),
                        np.array([index[float(d)] for d in nb_depth[line]], dtype=np.int64)]
    band_of = np.zeros(n + 1, dtype="int16")
    if n:
        reg = np.concatenate(pairs_region).astype(np.int64)
        lev = np.concatenate(pairs_level)
        counts = np.zeros((n + 1, len(levels)), dtype=np.int64)
        np.add.at(counts, (reg, lev), 1)
        total = counts.sum(axis=1, keepdims=True)
        share = counts / np.maximum(total, 1)
        # The shallowest level with a real share of the border is the band;
        # a region with no such level takes the level with most border cells.
        real = share >= BORDER_SHARE
        first = np.where(real.any(axis=1), real.argmax(axis=1), counts.argmax(axis=1))
        band_of[:] = first.astype("int16")
    bands = np.full(lake.shape, -1, dtype="int16")
    inside = regions > 0
    bands[inside] = band_of[regions[inside]]
    bands[on_line] = np.array([index[float(d)] for d in contours[on_line]], dtype="int16")
    depth = interpolate(bands, levels, GRID_M)
    depth[on_line] = contours[on_line]
    return depth, levels


# --- terrain ---------------------------------------------------------------------


def fetch_chunk(key, folder: Path) -> str:
    target = folder / f"dtm{DTM_RES_M:g}m_{key[0]}_{key[1]}.tif"
    empty = target.with_suffix(".empty")
    if target.exists() or empty.exists():
        return "cached"
    west, south = key[0] * CHUNK_M, key[1] * CHUNK_M
    params = {"service": "WCS", "version": "1.0.0", "request": "GetCoverage", "coverage": SURVEY["dtmCoverage"],
              "CRS": "EPSG:25833", "BBOX": f"{west},{south},{west + CHUNK_M},{south + CHUNK_M}",
              "WIDTH": str(CHUNK_PX), "HEIGHT": str(CHUNK_PX), "FORMAT": "GeoTIFF"}
    url = SURVEY["dtmWcs"] + "?" + urllib.parse.urlencode(params)
    raw = target.with_name(f"{target.name}.{os.getpid()}.raw")  # two shards may fetch one chunk
    for attempt in range(1, 5):
        try:
            with urllib.request.urlopen(url, timeout=180) as r:
                if "tiff" not in (r.headers.get("Content-Type") or ""):
                    raise ValueError(f"not a GeoTIFF: {r.headers.get('Content-Type')}")
                raw.write_bytes(r.read())
            break
        except (urllib.error.URLError, TimeoutError, OSError, ValueError):
            raw.unlink(missing_ok=True)
            if attempt == 4:
                raise
            time.sleep(10 * attempt)
    with rasterio.open(raw) as ds:
        a = ds.read(1).astype("float32")
        nod = ds.nodata
        bounds_ok = all(abs(v - e) < 1e-6 for v, e in zip(ds.bounds, (west, south, west + CHUNK_M, south + CHUNK_M)))
        shape_ok = ds.shape == (CHUNK_PX, CHUNK_PX)
    raw.unlink()
    if not (bounds_ok and shape_ok):
        raise ValueError(f"WCS answered another grid than {west},{south} 1 km at {DTM_RES_M:g} m")
    valid = np.isfinite(a) & (a > -1000) & (a < MAX_DTM_M) & (a != (nod if nod is not None else NODATA))
    if not valid.any():
        empty.touch()
        return "no data"
    partial = target.with_name(f"{target.name}.{os.getpid()}.part")
    with rasterio.open(partial, "w", driver="GTiff", width=CHUNK_PX, height=CHUNK_PX, count=1, dtype="float32",
                       crs=SRC_CRS, transform=from_origin(west, south + CHUNK_M, DTM_RES_M, DTM_RES_M), nodata=NODATA,
                       compress="deflate", predictor=3, tiled=True) as out:
        out.write(np.where(valid, a, NODATA).astype("float32"), 1)
    try:
        partial.replace(target)
    except PermissionError:  # the other shard wrote it first and has it open
        partial.unlink(missing_ok=True)
    return "written"


def dtm_level(lake: np.ndarray, transform, tiles: list[Path]) -> tuple[float, float, str]:
    """Water level from the DTM over the lake, 20 m off the shore: the most
    common 0.1 m bin when it holds MIN_MODE_SHARE (as for Brandenburg),
    else the median when LEVEL_MIN_SHARE (LEVEL_SURE_SHARE unless the NVE height confirms it) lie within LEVEL_TOLERANCE_M of it
    (a lake flown in parts, whose surface differs by a few decimetres).
    Returns (level, share, method); NaN when neither holds."""
    inner = binary_erosion(lake, iterations=LEVEL_INSET)
    r, c = np.nonzero(inner if inner.any() else lake)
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
            values.append(v[(v > NODATA) & (v < MAX_DTM_M)])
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
        return round(median, 2), share, "dtm-median-over-lake"  # unrounded: it is compared with LEVEL_SURE_SHARE
    return round(median, 2), share, "none"


def shore_chunks(lake: np.ndarray, transform, cache: Path, lake_id: str, nr: int) -> Path:
    """DTM chunks within SHORE_M of the lake, except those wholly inside it."""
    reach = int(SHORE_M / GRID_M) + 1
    # The lake grid has only a few cells of margin; pad it by the shore distance,
    # or the dilation is cut off at its edge and the chunks beyond are never fetched.
    padded = np.pad(lake, reach)
    near = binary_dilation(padded, iterations=reach)
    deep = binary_erosion(padded, iterations=2, border_value=0)
    r, c = np.nonzero(near & ~deep)
    xs = transform.c + (c - reach + 0.5) * GRID_M
    ys = transform.f - (r - reach + 0.5) * GRID_M
    keys = sorted(set(zip((xs // CHUNK_M).astype(int).tolist(), (ys // CHUNK_M).astype(int).tolist())))
    folder = cache / "shore" / str(nr)  # by lake number: a renamed lake keeps its chunks
    folder.mkdir(parents=True, exist_ok=True)
    counts: dict[str, int] = {}
    pool = ThreadPoolExecutor(WORKERS)
    try:
        for result in pool.map(lambda k: fetch_chunk(k, folder), keys):
            counts[result] = counts.get(result, 0) + 1
    except BaseException:
        pool.shutdown(wait=True, cancel_futures=True)
        raise
    pool.shutdown()
    print(f"{lake_id}: DTM chunks {counts}", flush=True)
    return folder


# --- one lake ----------------------------------------------------------------------


def write_grid_zip(path: Path, values: np.ndarray, transform) -> None:
    tif = path.with_suffix(".tif")
    with rasterio.open(tif, "w", driver="GTiff", width=values.shape[1], height=values.shape[0], count=1,
                       dtype="float32", crs=SRC_CRS, transform=transform, nodata=NODATA,
                       compress="deflate", predictor=3, tiled=True) as ds:
        ds.write(np.where(np.isnan(values), NODATA, values).astype("float32"), 1)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_STORED) as zf:
        zf.write(tif, tif.name)
    tif.unlink()


# Letters NFKD does not decompose, which slug() would drop (Bjørkedalsvatnet,
# Skuođđojávri); ids are part of the asset names and must read well.
NORDIC = str.maketrans({"ø": "o", "Ø": "O", "æ": "ae", "Æ": "Ae", "đ": "d", "Đ": "D", "ŋ": "n", "Ŋ": "N",
                        "ŧ": "t", "Ŧ": "T", "ʒ": "z", "Ʒ": "Z"})


def lake_slug(name: str) -> str:
    return slug(name.translate(NORDIC))


class Skip(Exception):
    pass


def build_lake(nr: int, meta: dict, lake_id: str, cache: Path, out: Path) -> None:
    rings, lines, attrs = lake_data(nr, cache)
    if not rings:
        raise Skip("no lake polygon")
    if len(lines) < MIN_CONTOURS:
        raise Skip(f"{len(lines)} contours")
    transform, shape = grid_around(rings)
    lake = lake_mask(rings, transform, shape)
    parts, n = label(lake)
    if not n or np.bincount(parts.ravel())[1:].max() * GRID_M**2 < MIN_AREA_M2:
        raise Skip("lake smaller than the outline minimum")
    depth, levels = depth_grid(lake, contour_depth(lines, transform, shape))
    if len(levels) < 3:
        raise Skip(f"{len(levels) - 1} contour levels inside the lake polygon")
    # A pit is extrapolated half a contour interval below its last contour;
    # the NVE's stated maximum depth caps it.
    deepest = meta.get("maksdyp_m")
    if deepest and deepest >= levels[-1]:
        depth = np.minimum(depth, np.float32(deepest))
    grids = cache / "grids"
    grids.mkdir(parents=True, exist_ok=True)
    grid_zip = grids / f"{lake_id}.zip"
    write_grid_zip(grid_zip, -depth, transform)
    try:
        shore = shore_chunks(lake, transform, cache, lake_id, nr)
    except (OSError, ValueError, rasterio.errors.RasterioIOError) as error:
        raise Skip(f"DTM fetch failed ({error})") from error
    tiles = sorted(shore.glob(f"dtm{DTM_RES_M:g}m_*.tif"))
    if not tiles:
        raise Skip("no DTM around the lake")
    level, share, level_method = dtm_level(lake, transform, tiles)
    if level_method == "none":
        raise Skip(f"no clear DTM water level ({level} m, share {share})")
    nve = attrs.get("hoyde")
    weak = level_method == "dtm-median-over-lake" and share < LEVEL_SURE_SHARE  # a modal level is not weak
    if nve is not None and abs(level - nve) > LEVEL_NVE_TOLERANCE_M:
        print(f"{lake_id}: WARNING DTM level {level} m against NVE height {nve} m", flush=True)
        if weak:
            raise Skip(f"weak DTM water level ({level} m, share {share}) disagrees with NVE height {nve} m")
    elif nve is None and weak:
        raise Skip(f"weak DTM water level ({level} m, share {share}) and no NVE height to confirm it")
    write_grid_zip(grid_zip, level - depth, transform)
    try:
        outline(grid_zip, SRC_CRS)
    except SystemExit:
        raise Skip("no outline of 2 ha or more in the grid")
    sources = {s["id"]: s for s in CONFIG["sources"]}
    ids = [SURVEY["sourceId"], SURVEY["shoreSourceId"]]
    subprocess.run(
        [sys.executable, str(HERE / "build_water.py"), str(grid_zip), "--name", lake_id, "--out", str(out),
         "--crs", SURVEY["crs"], "--max-zoom", str(MAX_ZOOM), "--shore", str(shore),
         "--attribution", "; ".join(sources[i]["attribution"] for i in ids)],
        check=True,
    )
    h, w = shape
    bounds = (transform.c, transform.f - h * GRID_M, transform.c + w * GRID_M, transform.f)
    year = meta.get("oppmaltaar")
    method = (meta.get("oppmaltmetode") or "unknown method").lower()
    interval = meta.get("ekvidistanse_m")
    info = {
        "id": lake_id,
        "name": attrs.get("navn") or meta.get("innsjonavn") or f"Innsjø {nr}",
        "country": "NO",
        "sourceId": SURVEY["sourceId"],
        "shoreSourceId": SURVEY["shoreSourceId"],
        "bbox": [round(v, 5) for v in transform_bounds(SRC_CRS, CRS.from_epsg(4326), *bounds)],
        "waterLevelM": level,
        "waterLevelMethod": level_method,
        "waterLevelShare": round(share, 3),
        "nveHeightM": attrs.get("hoyde"),
        "regulated": bool(attrs.get("magasinnr")),
        "maxDepthM": round(float(np.nanmax(depth)), 1),
        "contours": len(lines),
        "contourLevels": len(levels) - 1,
        "vatnLnr": nr,
        "sourceDatetime": f"{year}-01-01T00:00:00Z" if year and year > 1800 else "",
        "bedSurvey": {
            "method": f"{method}{f', {year}' if year and year > 1800 else ''}; NVE depth contours"
                      f"{f' every {interval:g} m' if interval else ''}, interpolated between the contours",
            "interpolated": True,
        },
        "method": "published",
        "href": SURVEY["service"],
        "gridZip": grid_zip.as_posix(),
        "crs": SURVEY["crs"],
    }
    if interval:
        info["bedSurvey"]["contourIntervalM"] = interval
    (out / f"{lake_id}-level.json").write_text(json.dumps(info, indent=2, ensure_ascii=False), "utf-8")
    print(f"{lake_id}: level {level} m (share {share:.3f}), depth {info['maxDepthM']} m, {len(lines)} contours", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("lakes", nargs="*", type=int, help="lake numbers (vatnLnr); default all that pass the filters")
    parser.add_argument("--release", required=True)
    parser.add_argument("--cache", type=Path, default=Path("cache/no"))
    parser.add_argument("--min-depth", type=float, default=0.0)
    parser.add_argument("--list", action="store_true", help="list the depth maps, then exit")
    parser.add_argument("--shard", default="0/1", help="i/n: every n-th lake starting at i (run n side by side)")
    args = parser.parse_args()

    maps = depth_maps(args.cache)
    shard, shards = (int(v) for v in args.shard.split("/"))
    out = Path("build") / args.release
    out.mkdir(parents=True, exist_ok=True)
    for index, (nr, meta) in enumerate(sorted(maps.items())):
        if args.lakes and nr not in args.lakes:
            continue
        if index % shards != shard:
            continue
        lake_id = f"no-{lake_slug(meta.get('innsjonavn') or '') or 'innsjo'}-{nr}"
        if meta.get("digitaltprodukt") == SCANNED:
            continue
        if not args.lakes and (meta.get("maksdyp_m") or 0) < args.min_depth:
            continue
        if args.list:
            print(f"{nr}\t{lake_id}\t{meta.get('innsjonavn')}\t{meta.get('maksdyp_m')} m\t{meta.get('oppmaltaar')}\t"
                  f"{meta.get('oppmaltmetode')}\t{meta.get('ekvidistanse_m')}")
            continue
        if (out / f"{lake_id}.pmtiles").exists() and (out / f"{lake_id}-level.json").exists():
            print(f"{lake_id}: built")
            continue
        try:
            build_lake(nr, meta, lake_id, args.cache, out)
        except Skip as reason:
            print(f"{lake_id}: {reason}, skipped", flush=True)


if __name__ == "__main__":
    main()
