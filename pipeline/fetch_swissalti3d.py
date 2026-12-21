"""Download swissALTI3D terrain tiles around a lake for the shore ring.

swissALTI3D is published as 1 km tiles (LV95, heights LN02, cloud-optimized
GeoTIFF) and every tile exists in several survey years. For a bounding box,
this script lists the tiles via the swisstopo STAC API, keeps the newest year
of each tile, and downloads the chosen resolution into cache/swissalti3d/,
verifying each file against the server's SHA-256 (`X-Amz-Meta-Sha256`).

Only a ring of tiles is fetched: every 1 km tile within the margin of the
lake's shoreline. Tiles the lake bed data covers completely are skipped (the
bathymetry fills them), and so are dry tiles farther from the water than the
margin. The ring is found from a coarse (25 m) read of the swissBATHY3D grid.

Usage:
    python pipeline/fetch_swissalti3d.py cache/swissbathy3d_walensee_2056_5728.esriasciigrid.zip
    python pipeline/fetch_swissalti3d.py <lake zip> --margin 1000 --resolution 0.5 --dry-run
"""

from __future__ import annotations

import argparse
import json
import re
import zipfile
from pathlib import Path

import numpy as np
import rasterio
from rasterio.crs import CRS
from rasterio.warp import transform_bounds

from fetch_swisstopo import _get, remote_checksum, sha256_of

STAC = "https://data.geo.admin.ch/api/stac/v1/collections/ch.swisstopo.swissalti3d/items"
TILE_ID = re.compile(r"swissalti3d_(\d{4})_(\d{4})-(\d{4})$")


def lake_bounds_lv95(zip_path: Path) -> tuple[float, float, float, float]:
    """Union of the grid extents inside a swissBATHY3D zip (LV95 metres)."""
    left = bottom = float("inf")
    right = top = float("-inf")
    names = [n for n in zipfile.ZipFile(zip_path).namelist() if n.lower().endswith(".asc")]
    for name in names:
        with rasterio.open(f"/vsizip/{zip_path.as_posix()}/{name}") as ds:
            b = ds.bounds
            left, bottom = min(left, b.left), min(bottom, b.bottom)
            right, top = max(right, b.right), max(top, b.top)
    return left, bottom, right, top


COARSE_M = 25.0  # sample spacing for the ring detection


def ring_tiles(zip_path: Path, margin_m: float) -> set[tuple[int, int]]:
    """1 km tiles (x km, y km) within the margin of the lake's shoreline."""
    left, bottom, right, top = lake_bounds_lv95(zip_path)
    pad = int(np.ceil(margin_m / 1000.0))
    x0, y0 = int(left // 1000) - pad, int(bottom // 1000) - pad
    nx = int(right // 1000) + pad - x0 + 1
    ny = int(top // 1000) + pad - y0 + 1
    wet = np.zeros((ny, nx), dtype=np.int64)
    seen = np.zeros((ny, nx), dtype=np.int64)
    names = [n for n in zipfile.ZipFile(zip_path).namelist() if n.lower().endswith(".asc")]
    for name in names:
        with rasterio.open(f"/vsizip/{zip_path.as_posix()}/{name}") as ds:
            step = max(1, int(round(COARSE_M / ds.res[0])))
            h, w = max(1, ds.height // step), max(1, ds.width // step)
            a = ds.read(1, out_shape=(h, w), masked=True)
            b = ds.bounds
            xs = b.left + (np.arange(w) + 0.5) * (b.right - b.left) / w
            ys = b.top - (np.arange(h) + 0.5) * (b.top - b.bottom) / h
            cx = (xs // 1000).astype(int) - x0
            cy = (ys // 1000).astype(int) - y0
            gx, gy = np.meshgrid(cx, cy)
            valid = ~np.ma.getmaskarray(a) & np.isfinite(a.filled(np.nan))
            np.add.at(wet, (gy[valid], gx[valid]), 1)
            np.add.at(seen, (gy, gx), 1)
    # A tile is fully lake when every sample inside it has lake bed data.
    samples_per_tile = (1000.0 / COARSE_M) ** 2
    any_wet = wet > 0
    full = wet >= samples_per_tile * 0.999
    near = np.zeros_like(any_wet)
    for dy in range(-pad, pad + 1):
        for dx in range(-pad, pad + 1):
            near |= np.roll(np.roll(any_wet, dy, axis=0), dx, axis=1)
    keep = near & ~full
    return {(x0 + int(x), y0 + int(y)) for y, x in zip(*np.nonzero(keep))}


def list_tiles(bounds_lv95, resolution: str) -> dict[tuple[int, int], tuple[int, str]]:
    """Newest (year, href) per 1 km tile (x km, y km) intersecting the bounds."""
    west, south, east, north = transform_bounds(
        CRS.from_epsg(2056), CRS.from_epsg(4326), *bounds_lv95
    )
    url: str | None = f"{STAC}?bbox={west},{south},{east},{north}&limit=100"
    best: dict[tuple[int, int], tuple[int, str]] = {}
    suffix = f"_{resolution}_2056_5728.tif"
    x0, y0 = int(bounds_lv95[0] // 1000), int(bounds_lv95[1] // 1000)
    x1, y1 = int(bounds_lv95[2] // 1000), int(bounds_lv95[3] // 1000)
    while url:
        with _get(url) as response:
            page = json.load(response)
        for feature in page["features"]:
            m = TILE_ID.match(feature["id"])
            if not m:
                continue
            year, tx, ty = int(m[1]), int(m[2]), int(m[3])  # km in LV95
            if not (x0 <= tx <= x1 and y0 <= ty <= y1):
                continue  # the WGS84 box is slightly larger than the LV95 one
            href = next(
                (a["href"] for a in feature["assets"].values() if a["href"].endswith(suffix)),
                None,
            )
            if href is None:
                continue
            if (tx, ty) not in best or year > best[(tx, ty)][0]:
                best[(tx, ty)] = (year, href)
        url = next(
            (link["href"] for link in page.get("links", []) if link.get("rel") == "next"),
            None,
        )
    return best


def drop_superseded(cache: Path, tx: int, ty: int, keep: Path) -> None:
    """Remove other cached versions (older survey, other resolution) of one
    tile. The builders and the water-level estimator read every TIFF in the
    folder, so a leftover would be merged in as a second copy of the tile."""
    for old in cache.glob(f"swissalti3d_????_{tx:04d}-{ty:04d}_*.tif"):
        if old != keep:
            print(f"removing superseded {old.name}")
            old.unlink()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("lake_zip", type=Path)
    parser.add_argument("--margin", type=float, default=1000, help="metres around the lake")
    parser.add_argument("--resolution", default="0.5", choices=["0.5", "2"])
    parser.add_argument("--cache", type=Path, default=Path("cache/swissalti3d"))
    parser.add_argument("--dry-run", action="store_true", help="list and size only")
    args = parser.parse_args()

    left, bottom, right, top = lake_bounds_lv95(args.lake_zip)
    bounds = (left - args.margin, bottom - args.margin, right + args.margin, top + args.margin)
    ring = ring_tiles(args.lake_zip, args.margin)
    tiles = {k: v for k, v in list_tiles(bounds, args.resolution).items() if k in ring}
    print(f"{len(tiles)} tiles (ring of {len(ring)} cells) in {bounds}")

    args.cache.mkdir(parents=True, exist_ok=True)
    total = 0
    for (tx, ty), (year, href) in sorted(tiles.items()):
        target = args.cache / href.rsplit("/", 1)[-1]
        expected, size = remote_checksum(href)
        total += size or 0
        if args.dry_run:
            continue
        if target.exists() and expected and sha256_of(target) == expected:
            drop_superseded(args.cache, tx, ty, target)
            continue
        partial = target.with_suffix(".part")
        with _get(href) as response, partial.open("wb") as out:
            while block := response.read(1 << 20):
                out.write(block)
        if expected and sha256_of(partial) != expected:
            partial.unlink()
            raise SystemExit(f"checksum mismatch for {href}")
        partial.replace(target)
        drop_superseded(args.cache, tx, ty, target)
    print(f"{'would download' if args.dry_run else 'done,'} {total / 1e6:.0f} MB")


if __name__ == "__main__":
    main()
