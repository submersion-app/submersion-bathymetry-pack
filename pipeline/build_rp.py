"""Build waters of Rhineland-Palatinate listed in pipeline/waters_de_rp.json.

Laacher See: a 1 m multibeam grid of 2021 on PANGAEA (CC BY 4.0), depths in
metres below the water level, in WGS84. It covers about 84 % of the lake;
the vegetated nearshore zone (down to about 2 m) was not surveyed. Per water
this script

1. downloads the depth grid (checked against its MD5) and the LVermGeo RLP
   DGM1 tiles (1 km, EPSG:25832, DHHN2016, dl-de/by-2-0) within reach of the
   1 km shore ring,
2. reprojects the depths to EPSG:25832 on a 1 m grid,
3. takes the water level from DGM1 over the surveyed area (the most common
   0.1 m bin, as for Brandenburg; DGM1 holds water surfaces flat),
4. finds the whole water surface: DGM1 cells within LEVEL_BAND_M of the
   level, connected to the surveyed area, and fills the unsurveyed nearshore
   zone by triangulating the surveyed edge with the shore line at depth 0,
5. writes lake bed elevation = level - depth and runs build_water.py with
   the DGM1 tiles as shore terrain.

    python pipeline/build_rp.py --release v0
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import subprocess
import sys
import urllib.request
import zipfile
from pathlib import Path

import numpy as np
import rasterio
from rasterio.crs import CRS
from rasterio.transform import from_origin
from rasterio.warp import Resampling, reproject, transform_bounds
from scipy.ndimage import binary_dilation, label

from build_bb import MIN_MODE_SHARE, dgm_level
from fetch_swisstopo import sha256_of
from soundings import download, tin_depth

HERE = Path(__file__).resolve().parent
CONFIG = json.loads((HERE / "waters_de_rp.json").read_text("utf-8"))
DGM = CONFIG["dgm"]
CRS_RP = CRS.from_user_input(DGM["crs"])
GRID_M = 1.0
SHORE_PAD_M = 1100.0  # DGM1 tiles fetched around the water (shore ring 1 km)
LEVEL_BAND_M = 0.15  # DGM1 cells this close to the level count as water surface
EDGE_M = 15  # surveyed cells this close to the gap anchor the nearshore fill
NODATA = -9999.0


def md5_of(path: Path) -> str:
    h = hashlib.md5()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def fetch_depth(water: dict, cache: Path) -> Path:
    target = cache / water["id"] / water["url"].rsplit("/", 1)[-1]
    if not target.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
        print(f"{target.name}: downloading", flush=True)
        download(water["url"], target)
    if md5_of(target) != water["md5"]:
        raise SystemExit(f"{target}: MD5 differs from waters_de_rp.json; delete it and download again")
    return target


def tile_names(cache: Path) -> dict[tuple[int, int], str]:
    """(east km, north km) -> file name of the current DGM1 tile."""
    listing = cache / "dgm1" / DGM["tileList"].rsplit("/", 1)[-1]
    if not listing.exists():
        listing.parent.mkdir(parents=True, exist_ok=True)
        download(DGM["tileList"], listing)
    names = set(re.findall(r"dgm1_32_\d{3}_\d{4}_1_rp_\d{4}\.tif", listing.read_text("utf-8", errors="replace")))
    out: dict[tuple[int, int], str] = {}
    for n in sorted(names):  # the year is last, so a newer tile of a square wins
        e, nn = (int(v) for v in re.match(r"dgm1_32_(\d{3})_(\d{4})_", n).groups())
        out[(e, nn)] = n
    if not out:
        raise SystemExit(f"{listing}: no DGM1 tiles listed")
    return out


def fetch_dgm(bounds, cache: Path) -> list[Path]:
    names = tile_names(cache)
    left, bottom, right, top = bounds
    tiles = []
    for e in range(int((left - SHORE_PAD_M) // 1000), int((right + SHORE_PAD_M) // 1000) + 1):
        for n in range(int((bottom - SHORE_PAD_M) // 1000), int((top + SHORE_PAD_M) // 1000) + 1):
            name = names.get((e, n))
            if name is None:
                continue  # outside Rhineland-Palatinate
            path = cache / "dgm1" / name
            if not path.exists():
                download(DGM["tileUrl"] + name, path)
            tiles.append(path)
    return tiles


def depth_on_grid(path: Path):
    """The depth grid reprojected to EPSG:25832 on whole metres; NaN outside."""
    with rasterio.open(path) as src:
        left, bottom, right, top = transform_bounds(src.crs, CRS_RP, *src.bounds)
        left, bottom = math.floor(left) - 50, math.floor(bottom) - 50
        right, top = math.ceil(right) + 50, math.ceil(top) + 50
        dst_transform = from_origin(left, top, GRID_M, GRID_M)
        depth = np.full((int(top - bottom), int(right - left)), np.nan, dtype="float32")
        reproject(source=rasterio.band(src, 1), destination=depth, src_nodata=src.nodata,
                  dst_transform=dst_transform, dst_crs=CRS_RP, dst_nodata=np.nan, resampling=Resampling.bilinear)
    return depth, dst_transform


def dgm_on_grid(tiles: list[Path], shape, transform) -> np.ndarray:
    out = np.full(shape, np.nan, dtype="float32")
    for t in tiles:
        with rasterio.open(t) as ds:
            part = np.full(shape, np.nan, dtype="float32")
            reproject(source=rasterio.band(ds, 1), destination=part, src_nodata=ds.nodata,
                      dst_transform=transform, dst_crs=CRS_RP, dst_nodata=np.nan, resampling=Resampling.nearest)
            out = np.where(np.isnan(out), part, out)
    return out


def write_grid_zip(path: Path, bed: np.ndarray, transform) -> Path:
    tif = path.with_suffix(".tif")
    with rasterio.open(tif, "w", driver="GTiff", width=bed.shape[1], height=bed.shape[0], count=1, dtype="float32",
                       crs=CRS_RP, transform=transform, nodata=NODATA, compress="deflate", predictor=3, tiled=True) as ds:
        ds.write(np.where(np.isnan(bed), NODATA, bed).astype("float32"), 1)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_STORED) as zf:
        zf.write(tif, tif.name)
    tif.unlink()
    return path


def build(water: dict, sources: dict, cache: Path, out: Path, grids: Path) -> None:
    wid = water["id"]
    depth_path = fetch_depth(water, cache)
    depth, transform = depth_on_grid(depth_path)
    h, w = depth.shape
    bounds = (transform.c, transform.f - h * GRID_M, transform.c + w * GRID_M, transform.f)
    tiles = fetch_dgm(bounds, cache)
    grids.mkdir(parents=True, exist_ok=True)
    grid_zip = grids / f"{wid}.zip"

    # The level from DGM1 over the surveyed area (depths as negative heights
    # only mark where it is; dgm_level reads its mask).
    write_grid_zip(grid_zip, -depth, transform)
    level, share = dgm_level(grid_zip, tiles)
    if not share >= MIN_MODE_SHARE:
        raise SystemExit(f"{wid}: no clear DGM1 water level ({level} m, share {share})")

    # The whole water surface: flat DGM1 cells at the level, connected to the
    # surveyed area; the gap between survey and shore is filled from both.
    surveyed = np.isfinite(depth)
    dgm = dgm_on_grid(tiles, depth.shape, transform)
    flat = np.abs(dgm - level) <= LEVEL_BAND_M
    parts, _ = label(flat | surveyed)
    keep = np.unique(parts[surveyed])
    water_mask = np.isin(parts, keep[keep > 0])
    gap = water_mask & ~surveyed
    anchor = surveyed & binary_dilation(gap, iterations=EDGE_M)
    r, c = np.nonzero(anchor)
    x, y = transform.c + (c + 0.5) * GRID_M, transform.f - (r + 0.5) * GRID_M
    filled = tin_depth(gap, transform, x, y, depth[r, c], GRID_M, shore=water_mask)
    full = np.where(surveyed, depth, filled)
    gap_share = float(gap.sum() / water_mask.sum())
    write_grid_zip(grid_zip, level - full, transform)

    shore = cache / "shore" / wid
    shore.mkdir(parents=True, exist_ok=True)
    for old in shore.glob("*.tif"):
        old.unlink()
    for t in tiles:
        os.link(t, shore / t.name)
    ids = [water["sourceId"], water["shoreSourceId"]]
    subprocess.run(
        [sys.executable, str(HERE / "build_water.py"), str(grid_zip), "--name", wid, "--out", str(out),
         "--crs", DGM["crs"], "--max-zoom", str(water["maxZoom"]), "--shore", str(shore),
         "--attribution", "; ".join(sources[i]["attribution"] for i in ids)],
        check=True,
    )
    info = {
        "id": wid,
        "name": water["name"],
        "country": water["country"],
        "sourceId": water["sourceId"],
        "shoreSourceId": water["shoreSourceId"],
        "bbox": [round(v, 5) for v in transform_bounds(CRS_RP, CRS.from_epsg(4326), *bounds)],
        "waterLevelM": level,
        "waterLevelMethod": "dgm1-over-lake-mask",
        "waterLevelShare": share,
        "verticalDatum": DGM["verticalDatum"],
        "maxDepthM": round(float(np.nanmax(depth)), 1),
        "nearshoreInterpolatedShare": round(gap_share, 3),
        "sourceDatetime": water["sourceDatetime"],
        "method": "published",
        "href": water["url"],
        "sourceSha256": sha256_of(depth_path),
        "gridZip": grid_zip.as_posix(),
        "crs": DGM["crs"],
    }
    if "countries" in water:
        info["countries"] = water["countries"]
    (out / f"{wid}-level.json").write_text(json.dumps(info, indent=2, ensure_ascii=False), "utf-8")
    print(f"{wid}: level {level} m (share {share}), depth {info['maxDepthM']} m, "
          f"nearshore interpolated {gap_share:.0%} of the surface, {len(tiles)} DGM1 tiles", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("waters", nargs="*", help="ids from waters_de_rp.json; default all")
    parser.add_argument("--release", required=True)
    parser.add_argument("--cache", type=Path, default=Path("cache/de/rp"))
    args = parser.parse_args()
    sources = {s["id"]: s for s in CONFIG["sources"]}
    out = Path("build") / args.release
    out.mkdir(parents=True, exist_ok=True)
    # Per release, so a newer build never overwrites the grids an older release's
    # level files point to (outlines.py reads them from there).
    grids = args.cache / "grids" / args.release
    for water in CONFIG["waters"]:
        if args.waters and water["id"] not in args.waters:
            continue
        build(water, sources, args.cache, out, grids)


if __name__ == "__main__":
    main()
