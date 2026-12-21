"""Shore terrain for Austrian waters from the BEV ALS DTM (1 m, CC BY 4.0).

The BEV publishes Austria's airborne laser terrain model as one GeoTIFF per
50 km square (EPSG:3035, internally tiled with overviews, named after the
square's south-west corner), in several editions. They are read over HTTP
range requests (GDAL /vsicurl/), only in 1 km chunks within reach of the
water: a whole square is several GB.

Each chunk is reprojected to the water's own CRS on a 1 m grid, because
build_water.py reads shore terrain in the lake's CRS, and written to
cache/at/shore/<water id>/. A function may shift the heights first (the
Danube's heights are relative to mean water, see build_donau.py).

The tile list comes from the data.gv.at catalogue and is cached; the newest
edition of every square is used.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Callable

import numpy as np
import rasterio
from rasterio.crs import CRS
from rasterio.transform import Affine, from_origin
from rasterio.warp import Resampling, reproject, transform, transform_bounds
from rasterio.windows import from_bounds

from build_water import open_lake

BEV_CRS = CRS.from_epsg(3035)
SQUARE_M = 50_000
CHUNK_M = 1000
REACH_CHUNKS = 1  # the shore ring is 1 km wide: neighbouring chunks cover it
MASK_M = 25.0
MARGIN_M = 3.0  # read beyond the chunk so bilinear resampling has neighbours
NODATA = -9999.0
WORKERS = 6
CATALOGUE = "https://www.data.gv.at/api/hub/search/search"
QUERY = "ALS DTM Höhenraster 1m"
GDAL_ENV = dict(GDAL_DISABLE_READDIR_ON_OPEN="EMPTY_DIR", CPL_VSIL_CURL_ALLOWED_EXTENSIONS=".tif",
                GDAL_HTTP_MAX_RETRY="4", GDAL_HTTP_RETRY_DELAY="5", GDAL_HTTP_TIMEOUT="60")
SHIFT_STEP = 25  # pixels (metres) between the points where a shift is computed

Shift = Callable[[np.ndarray, np.ndarray], np.ndarray]  # EPSG:3035 x, y -> metres to add


def tile_index(cache: Path) -> dict[tuple[int, int], str]:
    """(south, west) of every 50 km square -> URL of its newest edition."""
    path = cache / "bev_dtm_tiles.json"
    if not path.exists():
        urls, page = set(), 0
        while True:
            url = CATALOGUE + "?" + urllib.parse.urlencode({"q": QUERY, "filter": "dataset", "limit": 100, "page": page})
            with urllib.request.urlopen(url, timeout=120) as r:
                results = json.load(r)["result"]["results"]
            for res in results:
                for dist in res.get("distributions", []):
                    for u in (dist.get("access_url") or []) + (dist.get("download_url") or []):
                        if re.search(r"/ALS/DTM/\d{8}/(ALS_DTM_)?CRS3035RES50000mN\d+E\d+\.tif$", u):
                            urls.add(u)
            if not results:  # page on until the catalogue has nothing more
                break
            page += 1
        editions: dict[str, list[tuple[str, str]]] = {}
        for u in urls:
            m = re.search(r"/(\d{8})/(?:ALS_DTM_)?CRS3035RES50000mN(\d+)E(\d+)\.tif$", u)
            editions.setdefault(f"{m.group(2)},{m.group(3)}", []).append((m.group(1), u))
        # The edition folder is a date: the newest one per square wins.
        newest = {square: max(found)[1] for square, found in editions.items()}
        if not newest:
            raise SystemExit("BEV ALS DTM: no tiles found in the data.gv.at catalogue")
        cache.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(newest, indent=1, sort_keys=True), "utf-8")
    return {tuple(int(v) for v in k.split(",")): u for k, u in json.loads(path.read_text("utf-8")).items()}


def wet_chunks(zip_path: Path, crs: CRS) -> set[tuple[int, int]]:
    """EPSG:3035 1 km chunks (west, south in km) that hold the water's data,
    found on a MASK_M sample of its grid."""
    keys: set[tuple[int, int]] = set()
    for ds in open_lake(zip_path):
        with ds:
            step = max(1, int(round(MASK_M / ds.res[0])))
            h, w = max(1, ds.height // step), max(1, ds.width // step)
            a = ds.read(1, out_shape=(h, w), masked=True)
            r, c = np.nonzero(~np.ma.getmaskarray(a) & (a.filled(NODATA) > NODATA))
            if not len(r):
                continue
            t = ds.transform * Affine.scale(ds.width / w, ds.height / h)
            xs, ys = t * (c + 0.5, r + 0.5)
            ex, ey = transform(crs, BEV_CRS, list(xs), list(ys))
            keys |= set(zip((np.floor(np.asarray(ex) / CHUNK_M)).astype(int).tolist(),
                            (np.floor(np.asarray(ey) / CHUNK_M)).astype(int).tolist()))
    return {(x + dx, y + dy) for x, y in keys for dx in range(-REACH_CHUNKS, REACH_CHUNKS + 1)
            for dy in range(-REACH_CHUNKS, REACH_CHUNKS + 1)}


def write_chunk(key, tiles, crs: CRS, folder: Path, shift: Shift | None) -> str:
    """Read one chunk, shift, reproject to crs and write it; returns what happened."""
    target = folder / f"bev_{key[0]}_{key[1]}.tif"
    empty = target.with_suffix(".empty")
    if target.exists() or empty.exists():
        return "cached"
    west, south = key[0] * CHUNK_M, key[1] * CHUNK_M
    square = (south // SQUARE_M * SQUARE_M, west // SQUARE_M * SQUARE_M)
    url = tiles.get(square)
    if url is None:
        empty.touch()
        return "outside Austria"
    box = (west - MARGIN_M, south - MARGIN_M, west + CHUNK_M + MARGIN_M, south + CHUNK_M + MARGIN_M)
    for attempt in range(1, 5):
        try:
            with rasterio.Env(**GDAL_ENV), rasterio.open("/vsicurl/" + url) as ds:
                window = from_bounds(*box, ds.transform).round_offsets().round_lengths()
                src = ds.read(1, window=window, boundless=True, fill_value=NODATA)
                src_transform = ds.window_transform(window)
            break
        except rasterio.errors.RasterioIOError:
            if attempt == 4:
                raise
            time.sleep(10 * attempt)
    valid = src > NODATA
    if not valid.any():
        empty.touch()
        return "no data"
    src = np.where(valid, src, np.nan).astype("float32")
    if shift is not None:
        # Computed at the centre of every SHIFT_STEP block and applied to it.
        half = SHIFT_STEP // 2
        rows, cols = np.mgrid[half : src.shape[0] + SHIFT_STEP : SHIFT_STEP, half : src.shape[1] + SHIFT_STEP : SHIFT_STEP]
        xs, ys = src_transform * (cols + 0.5, rows + 0.5)
        coarse = shift(np.ravel(xs), np.ravel(ys)).reshape(rows.shape).astype("float32")
        ri = np.minimum(np.arange(src.shape[0]) // SHIFT_STEP, coarse.shape[0] - 1)
        ci = np.minimum(np.arange(src.shape[1]) // SHIFT_STEP, coarse.shape[1] - 1)
        src = src + coarse[np.ix_(ri, ci)]
    left, bottom, right, top = transform_bounds(BEV_CRS, crs, west, south, west + CHUNK_M, south + CHUNK_M)
    left, bottom, right, top = math.floor(left), math.floor(bottom), math.ceil(right), math.ceil(top)
    dst_transform = from_origin(left, top, 1.0, 1.0)
    dst = np.full((top - bottom, right - left), np.nan, dtype="float32")
    reproject(source=src, destination=dst, src_transform=src_transform, src_crs=BEV_CRS,
              dst_transform=dst_transform, dst_crs=crs, src_nodata=np.nan, dst_nodata=np.nan,
              resampling=Resampling.bilinear)
    if np.isnan(dst).all():
        empty.touch()
        return "no data"
    partial = target.with_name(target.name + ".part")  # not *.tif, so build_water never reads it
    with rasterio.open(partial, "w", driver="GTiff", width=dst.shape[1], height=dst.shape[0], count=1,
                       dtype="float32", crs=crs, transform=dst_transform, nodata=NODATA,
                       compress="deflate", predictor=3, tiled=True) as out:
        out.write(np.where(np.isnan(dst), NODATA, dst).astype("float32"), 1)
    partial.replace(target)
    return "written"


def shore_folder(water_id: str, zip_path: Path, crs: str, cache: Path, shift: Shift | None = None,
                 variant: str = "") -> Path:
    """Fetch the BEV shore chunks around a water into cache/shore/<water_id>/
    and return that folder (for build_water.py --shore).

    variant names what the shift depends on (the Danube's level, mean water
    table and hectometre markers). The BEV tile list (bev_dtm_tiles.json) is
    part of the identity as well: when the variant, the tile list or the CRS
    differs from what the folder was built with (meta.json), the folder is
    emptied, so stale heights and missing-data marks are never reused. A
    folder without meta.json is taken as current."""
    crs_obj = CRS.from_user_input(crs)
    tiles = tile_index(cache)
    keys = sorted(wet_chunks(zip_path, crs_obj))
    folder = cache / "shore" / water_id
    folder.mkdir(parents=True, exist_ok=True)
    meta_path = folder / "meta.json"
    tiles_sha = hashlib.sha256((cache / "bev_dtm_tiles.json").read_bytes()).hexdigest()[:12]
    meta = {"crs": crs, "variant": variant, "tiles": tiles_sha}
    if meta_path.exists() and json.loads(meta_path.read_text("utf-8")) != meta:
        print(f"{water_id}: shore cache built for {meta_path.read_text('utf-8')}, emptied", flush=True)
        for old in folder.iterdir():
            old.unlink()
    meta_path.write_text(json.dumps(meta), "utf-8")
    print(f"{water_id}: {len(keys)} BEV chunks of 1 km", flush=True)
    counts: dict[str, int] = {}
    pool = ThreadPoolExecutor(WORKERS)
    try:
        for n, result in enumerate(pool.map(lambda k: write_chunk(k, tiles, crs_obj, folder, shift), keys), 1):
            counts[result] = counts.get(result, 0) + 1
            if n % 100 == 0:
                print(f"{water_id}: {n}/{len(keys)} chunks", flush=True)
    except BaseException:
        pool.shutdown(wait=True, cancel_futures=True)
        raise
    pool.shutdown()
    print(f"{water_id}: shore chunks {counts}", flush=True)
    if not any(folder.glob("*.tif")):
        raise SystemExit(f"{water_id}: no BEV terrain around the water")
    return folder

