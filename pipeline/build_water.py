"""Build one water body's PMTiles archive block by block.

Production counterpart of prototype.py: writes only the chosen format
(Terrarium WebP lossless, 256 px tiles) and never holds the whole lake in
memory. The finest level is produced in blocks of 16 x 16 tiles; each block
reads only the source grids that overlap it, so memory stays at a few hundred
MB whether the lake is Walensee or Bodensee.

Levels:
- z17, z16, z15 (finest three) are cut from each block directly;
- z14 is accumulated from the blocks into one small array;
- z13 .. min zoom are averaged from z14 as in prototype.py.

Usage:
    python pipeline/build_water.py cache/swissbathy3d_walensee_2056_5728.esriasciigrid.zip \
        --name walensee [--shore cache/swissalti3d] [--max-zoom 17] [--min-zoom 10]
"""

from __future__ import annotations

import argparse
import json
import math
import os
import time
import zipfile
from pathlib import Path

import numpy as np
import rasterio
from pmtiles.tile import Compression, TileType, zxy_to_tileid
from pmtiles.writer import Writer
from rasterio.crs import CRS
from rasterio.merge import merge
from rasterio.transform import Affine
from rasterio.warp import Resampling, reproject

from archive import normalise_gzip_headers
from prototype import (
    LV95,
    ORIGIN,
    WEB_MERCATOR,
    Level,
    bounds_lat_lon,
    downsample,
    encode_terrarium,
    level_range,
    pixel_size,
    tiles,
)
from warp_check import check_blocks
import prototype

BLOCK_TILES = 16  # finest-level tiles per block edge (4096 px)
LEVELS_IN_BLOCK = 3  # z17, z16, z15 are cut per block; z14 is accumulated
COARSE_STEP = 1 << LEVELS_IN_BLOCK  # 8: z17 pixels per z14 pixel

# Reference system of the source grids. LV95 for swisstopo; other sources set
# it with --crs (their files may lack the datum shift to WGS84, so the EPSG
# code is given explicitly rather than read from the file).
SRC_CRS = LV95


def open_lake(zip_path: Path) -> list[rasterio.io.DatasetReader]:
    """The elevation grids in a source zip: ESRI ASCII (swisstopo) or GeoTIFF."""
    names = [
        n
        for n in zipfile.ZipFile(zip_path).namelist()
        if n.lower().endswith((".asc", ".tif", ".tiff"))
    ]
    return [rasterio.open(f"/vsizip/{zip_path.as_posix()}/{n}") for n in names]


def union_bounds(datasets) -> tuple[float, float, float, float]:
    b = [ds.bounds for ds in datasets]
    return (
        min(x.left for x in b),
        min(x.bottom for x in b),
        max(x.right for x in b),
        max(x.top for x in b),
    )


def overlapping(datasets, bounds) -> list:
    left, bottom, right, top = bounds
    return [
        ds
        for ds in datasets
        if ds.bounds.left < right
        and ds.bounds.right > left
        and ds.bounds.bottom < top
        and ds.bounds.top > bottom
    ]


def block_lv95_bounds(dst_transform: Affine, size: int, margin: float = 50.0):
    """Source-CRS box around a Web Mercator block, padded for resampling."""
    from rasterio.warp import transform_bounds

    left = dst_transform.c
    top = dst_transform.f
    right = left + size * dst_transform.a
    bottom = top + size * dst_transform.e
    l, b, r, t = transform_bounds(WEB_MERCATOR, SRC_CRS, left, bottom, right, top)
    return l - margin, b - margin, r + margin, t + margin


MASK_M = 25.0  # resolution of the coarse lake-bed mask

# Shore land is kept up to this distance from the water (the lake-bed mask).
# Beyond it the archive has no data, so the terrain ends in a line that
# follows the lake instead of the staircase of the 1 km swissALTI3D tiles.
SHORE_M = 1000.0


class LakeMask:
    """Where the lake has bed data, at 25 m (LV95), to decide cheaply which
    blocks belong to the water body before reading them at full resolution."""

    def __init__(self, lake):
        b = union_bounds(lake)
        self.left, self.top = b[0], b[3]
        w = int(math.ceil((b[2] - b[0]) / MASK_M))
        h = int(math.ceil((b[3] - b[1]) / MASK_M))
        self.wet = np.zeros((h, w), dtype=bool)
        for ds in lake:
            step = max(1, int(round(MASK_M / ds.res[0])))
            hh, ww = max(1, ds.height // step), max(1, ds.width // step)
            a = ds.read(1, out_shape=(hh, ww), masked=True)
            valid = ~np.ma.getmaskarray(a) & (a.filled(-9999) > -9999)
            col0 = int((ds.bounds.left - self.left) / MASK_M)
            row0 = int((self.top - ds.bounds.top) / MASK_M)
            hh, ww = min(hh, h - row0), min(ww, w - col0)
            self.wet[row0 : row0 + hh, col0 : col0 + ww] |= valid[:hh, :ww]

    def any_in(self, box) -> bool:
        left, bottom, right, top = box
        c0 = max(0, int((left - self.left) / MASK_M))
        c1 = min(self.wet.shape[1], int(math.ceil((right - self.left) / MASK_M)))
        r0 = max(0, int((self.top - top) / MASK_M))
        r1 = min(self.wet.shape[0], int(math.ceil((self.top - bottom) / MASK_M)))
        return c0 < c1 and r0 < r1 and bool(self.wet[r0:r1, c0:c1].any())


class ShoreBand:
    """Distance from the water in metres, at the mask's 25 m (LV95), padded
    so land up to [SHORE_M] beyond the lake's bounding box is measured too."""

    def __init__(self, mask: LakeMask, width_m: float = SHORE_M):
        from scipy.ndimage import distance_transform_edt

        self.width_m = width_m
        pad = int(math.ceil(width_m / MASK_M)) + 2
        wet = np.pad(mask.wet, pad, constant_values=False)
        self.distance = (distance_transform_edt(~wet) * MASK_M).astype("float32")
        self.transform = Affine(
            MASK_M, 0, mask.left - pad * MASK_M, 0, -MASK_M, mask.top + pad * MASK_M
        )

    def clip(self, ground: np.ndarray, dst_transform: Affine) -> None:
        """Sets the land of a block farther than [width_m] from the water to
        NaN, in place. The distance is interpolated bilinearly, so the edge is
        a smooth line rather than 25 m steps."""
        near = np.full(ground.shape, np.inf, dtype="float32")
        reproject(
            source=self.distance,
            destination=near,
            src_transform=self.transform,
            src_crs=SRC_CRS,
            dst_transform=dst_transform,
            dst_crs=WEB_MERCATOR,
            dst_nodata=np.inf,
            resampling=Resampling.bilinear,
        )
        ground[~(near <= self.width_m)] = np.nan


def read_into(datasets, dst: np.ndarray, dst_transform: Affine, nodata: float) -> bool:
    """Reproject the part of `datasets` that overlaps the block into `dst`
    (NaN where there is no data). False when nothing overlaps."""
    box = block_lv95_bounds(dst_transform, dst.shape[0])
    hits = overlapping(datasets, box)
    if not hits:
        return False
    # Snap the window outward to the source pixel grid: an unaligned window
    # makes merge resample the source by a fraction of a pixel.
    res = hits[0].res[0]
    ox, oy = hits[0].bounds.left, hits[0].bounds.top
    left, bottom, right, top = box
    box = (
        ox + math.floor((left - ox) / res) * res,
        oy + math.floor((bottom - oy) / res) * res,
        ox + math.ceil((right - ox) / res) * res,
        oy + math.ceil((top - oy) / res) * res,
    )
    array, transform = merge(hits, bounds=box, nodata=nodata, dtype="float32")
    src = array[0]
    src[src <= nodata] = np.nan
    if np.isnan(src).all():
        return False
    reproject(
        source=src,
        destination=dst,
        src_transform=transform,
        src_crs=SRC_CRS,
        src_nodata=np.nan,
        dst_transform=dst_transform,
        dst_crs=WEB_MERCATOR,
        dst_nodata=np.nan,
        resampling=Resampling.bilinear,
    )
    return True


def mean2(data: np.ndarray, step: int) -> np.ndarray:
    h, w = data.shape
    blocks = data.reshape(h // step, step, w // step, step)
    with np.errstate(invalid="ignore"):
        return np.nanmean(blocks, axis=(1, 3)).astype("float32")


def build(
    zip_path: Path,
    name: str,
    max_zoom: int,
    min_zoom: int,
    out: Path,
    shore: list[Path],
    attribution: str | None = None,
):
    if min_zoom > max_zoom:
        raise SystemExit(f"--min-zoom {min_zoom} is above --max-zoom {max_zoom}")
    t_start = time.perf_counter()
    lake = open_lake(zip_path)
    land = [rasterio.open(p) for p in shore]
    bounds = union_bounds(lake + land)

    # Align the finest range to whole blocks, so blocks and the z14 array
    # line up with tile boundaries at every level they feed.
    tx0, ty0, cols, rows = level_range(bounds, max_zoom, SRC_CRS)
    tx1, ty1 = tx0 + cols, ty0 + rows
    tx0 -= tx0 % BLOCK_TILES
    ty0 -= ty0 % BLOCK_TILES
    tx1 += (-tx1) % BLOCK_TILES
    ty1 += (-ty1) % BLOCK_TILES
    cols, rows = tx1 - tx0, ty1 - ty0

    coarse_zoom = max_zoom - LEVELS_IN_BLOCK
    coarse = np.full(
        (rows * 256 // COARSE_STEP, cols * 256 // COARSE_STEP), np.nan, dtype="float32"
    )
    res = pixel_size(max_zoom)
    tile_m = 256 * res
    size = BLOCK_TILES * 256
    entries: list[tuple[int, bytes]] = []
    per_zoom: dict[int, list[int]] = {}
    lo = hi = None
    blocks_total = (cols // BLOCK_TILES) * (rows // BLOCK_TILES)
    blocks_with_data = 0

    # A block belongs to the water body when it or a neighbour has lake bed,
    # so the shore ring is not cut off at block edges near the shoreline.
    mask = LakeMask(lake)
    band = ShoreBand(mask) if land else None

    def block_transform(bx: int, by: int) -> Affine:
        return Affine(
            res, 0, -ORIGIN + (tx0 + bx * BLOCK_TILES) * tile_m,
            0, -res, ORIGIN - (ty0 + by * BLOCK_TILES) * tile_m,
        )

    bed_blocks = set()
    for by in range(rows // BLOCK_TILES):
        for bx in range(cols // BLOCK_TILES):
            if mask.any_in(block_lv95_bounds(block_transform(bx, by), size)):
                bed_blocks.add((bx, by))
    near_bed = {
        (bx + dx, by + dy) for bx, by in bed_blocks for dx in (-1, 0, 1) for dy in (-1, 0, 1)
    } if land else bed_blocks
    # Before anything is built: does the warp put every block in its place?
    check_blocks(
        SRC_CRS, WEB_MERCATOR, [block_transform(*b) for b in sorted(near_bed)], size, bounds
    )

    def emit(level: Level):
        if level.zoom < min_zoom:
            return  # below the requested minimum zoom
        for z, x, y, block in tiles(level, 256):
            data = encode_terrarium(block, "webp")
            entries.append((zxy_to_tileid(z, x, y), data))
            count, nbytes = per_zoom.get(z, [0, 0])
            per_zoom[z] = [count + 1, nbytes + len(data)]

    for by in range(rows // BLOCK_TILES):
        for bx in range(cols // BLOCK_TILES):
            if (bx, by) not in near_bed:
                continue
            btx = tx0 + bx * BLOCK_TILES
            bty = ty0 + by * BLOCK_TILES
            transform = block_transform(bx, by)
            bed = np.full((size, size), np.nan, dtype="float32")
            has_bed = read_into(lake, bed, transform, -9999) if (bx, by) in bed_blocks else False
            if land:
                ground = np.full((size, size), np.nan, dtype="float32")
                if read_into(land, ground, transform, -9999):
                    band.clip(ground, transform)
                    bed = np.where(np.isnan(bed), ground, bed)
                del ground
            if not np.isfinite(bed).any():
                continue  # neither lake bed nor shore in this block
            blocks_with_data += 1
            finite = bed[np.isfinite(bed)]
            if finite.size:
                lo = float(finite.min()) if lo is None else min(lo, float(finite.min()))
                hi = float(finite.max()) if hi is None else max(hi, float(finite.max()))

            level = Level(max_zoom, btx, bty, bed)
            for _ in range(LEVELS_IN_BLOCK):
                emit(level)
                level = Level(level.zoom - 1, level.tx0 // 2, level.ty0 // 2, mean2(level.data, 2))
            # `level` is now the block at z14: store it in the coarse array.
            cy = (bty - ty0) * 256 // COARSE_STEP
            cx = (btx - tx0) * 256 // COARSE_STEP
            n = size // COARSE_STEP
            coarse[cy : cy + n, cx : cx + n] = level.data
        print(f"row {by + 1}/{rows // BLOCK_TILES}: {len(entries)} tiles so far", flush=True)

    levels = [Level(coarse_zoom, tx0 // COARSE_STEP, ty0 // COARSE_STEP, coarse)]
    emit(levels[0])
    while levels[-1].zoom > min_zoom:
        levels.append(downsample(levels[-1]))
        emit(levels[-1])

    path = out / f"{name}.pmtiles"
    write(path, entries, per_zoom, levels[0], name, attribution or swisstopo_attribution(bool(land)))
    report = {
        "water": name,
        "elevation_range_m": [lo, hi],
        "blocks": [blocks_with_data, blocks_total],
        "tiles_per_zoom": {z: v[0] for z, v in sorted(per_zoom.items())},
        "bytes_per_zoom": {z: v[1] for z, v in sorted(per_zoom.items())},
        "file_bytes": path.stat().st_size,
        "seconds": round(time.perf_counter() - t_start, 1),
        "shore_tiles": len(land),
    }
    (out / f"{name}-report.json").write_text(json.dumps(report, indent=2))
    for ds in lake + land:
        ds.close()
    print(
        f"{path}: {report['file_bytes'] / 1e6:.1f} MB, {len(entries)} tiles, "
        f"{blocks_with_data}/{blocks_total} blocks, {report['seconds']} s"
    )


def swisstopo_attribution(has_shore: bool) -> str:
    return "(c) swisstopo (swissBATHY3D" + (", swissALTI3D)" if has_shore else ")")


def write(path: Path, entries, per_zoom, top: Level, name: str, attribution: str):
    entries.sort(key=lambda e: e[0])
    west, south, east, north = bounds_lat_lon(top)
    zooms = sorted(per_zoom)
    # Write next to the archive and replace it atomically: a hard link staged
    # by make_manifest.py keeps the old bytes, and a reader never sees a
    # half-written archive.
    tmp = path.with_name(path.name + ".tmp")
    try:
        with open(tmp, "wb") as f:
            writer = Writer(f)
            for tile_id, data in entries:
                writer.write_tile(tile_id, data)
            writer.finalize(
                {
                    "tile_type": TileType.WEBP,
                    "tile_compression": Compression.NONE,
                    "min_zoom": zooms[0],
                    "max_zoom": zooms[-1],
                    "min_lon_e7": int(west * 1e7),
                    "min_lat_e7": int(south * 1e7),
                    "max_lon_e7": int(east * 1e7),
                    "max_lat_e7": int(north * 1e7),
                    "center_zoom": zooms[0],
                    "center_lon_e7": int((west + east) / 2 * 1e7),
                    "center_lat_e7": int((south + north) / 2 * 1e7),
                },
                {
                    "name": name,
                    "encoding": "terrarium-webp",
                    "tile_size": 256,
                    "attribution": attribution,
                },
            )
        # The gzip headers name the machine's operating system; a fixed value
        # takes that difference between machines out of the file (archive.py).
        normalise_gzip_headers(tmp)
    except BaseException:  # Ctrl-C and a full disk too: leave no unfinished archive behind
        tmp.unlink(missing_ok=True)
        raise
    os.replace(tmp, path)


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("zip", type=Path)
    parser.add_argument("--name", required=True)
    parser.add_argument("--shore", type=Path, help="folder of swissALTI3D GeoTIFFs")
    parser.add_argument("--max-zoom", type=int, default=17)
    parser.add_argument("--min-zoom", type=int, default=10)
    parser.add_argument("--webp-method", type=int, default=4)
    parser.add_argument(
        "--quant",
        type=float,
        default=1 / 16,
        help="round elevations to this step (m); 0 keeps 4 mm Terrarium precision",
    )
    parser.add_argument("--out", type=Path, default=Path("build"))
    parser.add_argument("--crs", help="source reference system, e.g. EPSG:31258 (default LV95)")
    parser.add_argument("--attribution", help="attribution stored in the archive metadata")
    args = parser.parse_args()
    prototype.WEBP_METHOD = args.webp_method
    prototype.QUANT_M = args.quant
    if args.crs:
        global SRC_CRS
        SRC_CRS = CRS.from_user_input(args.crs)
    args.out.mkdir(parents=True, exist_ok=True)
    shore = sorted(args.shore.glob("*.tif")) if args.shore else []
    build(args.zip, args.name, args.max_zoom, args.min_zoom, args.out, shore, args.attribution)


if __name__ == "__main__":
    main()
