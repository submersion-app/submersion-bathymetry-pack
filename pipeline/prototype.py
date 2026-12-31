"""Prototype: build a Web Mercator elevation tile pyramid for one water body.

Measures pack size per zoom level, tile size (256 vs 512 px) and encoding
(Terrarium PNG, Terrarium WebP lossless, UInt16 offset/scale + Deflate), and
writes one PMTiles archive per variant to build/.

Usage:
    python pipeline/prototype.py cache/<swissbathy3d zip> --name walensee
"""

from __future__ import annotations

import argparse
import io
import json
import math
import time
import zipfile
import zlib
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import rasterio
from PIL import Image
from pmtiles.tile import Compression, TileType, zxy_to_tileid
from pmtiles.writer import Writer
from rasterio.crs import CRS
from rasterio.merge import merge
from rasterio.transform import Affine
from rasterio.warp import Resampling, reproject, transform_bounds

WEB_MERCATOR = CRS.from_epsg(3857)
# LV95 (EPSG:2056) with its datum shift to WGS84 written out: swisstopo's
# parameters, EPSG transformation 1676. The code alone leaves the choice of
# the shift to GDAL, whose warp drops it north of 47.81 degrees, where the
# area of use of EPSG:2056 ends. The northern end of Lake Constance lies
# beyond that, and landed about 180 m off (issue 23, see warp_check.py).
LV95 = CRS.from_proj4(
    "+proj=somerc +lat_0=46.9524055555556 +lon_0=7.43958333333333 +k_0=1"
    " +x_0=2600000 +y_0=1200000 +ellps=bessel"
    " +towgs84=674.374,15.056,405.346,0,0,0,0 +units=m +no_defs"
)
ORIGIN = 20037508.342789244  # half the Web Mercator world width, metres
NODATA_TERRARIUM = -32768.0  # encodes as RGB (0, 0, 0)
NODATA_U16 = 0xFFFF
U16_SCALE = 50  # 2 cm steps
QUANT_M = 0.0  # elevation rounding step in metres, 0 = exact
WEBP_METHOD = 6  # 0 (fast) .. 6 (smallest); set from --webp-method


def pixel_size(zoom256: int) -> float:
    """Web Mercator pixel size at a zoom level of 256 px tiles."""
    return 2 * ORIGIN / (256 * 2**zoom256)


@dataclass
class Level:
    """One pyramid level: pixels covering tiles [tx0, tx0 + cols) x [ty0, ty0 + rows)
    at zoom `zoom` (256 px tiles), NaN = no data."""

    zoom: int
    tx0: int
    ty0: int
    data: np.ndarray  # float32, shape (rows * 256, cols * 256)

    @property
    def cols(self) -> int:
        return self.data.shape[1] // 256

    @property
    def rows(self) -> int:
        return self.data.shape[0] // 256


def mosaic_from_zip(zip_path: Path) -> tuple[np.ndarray, Affine]:
    names = [
        n for n in zipfile.ZipFile(zip_path).namelist() if n.lower().endswith(".asc")
    ]
    datasets = [rasterio.open(f"/vsizip/{zip_path.as_posix()}/{n}") for n in names]
    try:
        array, transform = merge(datasets, nodata=-9999, dtype="float32")
    finally:
        for ds in datasets:
            ds.close()
    data = array[0]
    data[data == -9999] = np.nan
    return data, transform


def level_range(bounds_lv95, zoom: int, crs=None) -> tuple[int, int, int, int]:
    """Tile range (tx0, ty0, cols, rows) at `zoom` covering bounds given in
    `crs` (default LV95)."""
    left, bottom, right, top = bounds_lv95
    mx0, my0, mx1, my1 = transform_bounds(crs or LV95, WEB_MERCATOR, left, bottom, right, top)
    tile_m = 256 * pixel_size(zoom)
    tx0 = math.floor((mx0 + ORIGIN) / tile_m)
    tx1 = math.floor((mx1 + ORIGIN) / tile_m)
    ty0 = math.floor((ORIGIN - my1) / tile_m)
    ty1 = math.floor((ORIGIN - my0) / tile_m)
    return tx0, ty0, tx1 - tx0 + 1, ty1 - ty0 + 1


def array_bounds(src: np.ndarray, t: Affine) -> tuple[float, float, float, float]:
    h, w = src.shape
    return t.c, t.f + h * t.e, t.c + w * t.a, t.f


def reproject_to_level(
    src: np.ndarray,
    src_transform: Affine,
    zoom: int,
    tile_range: tuple[int, int, int, int] | None = None,
) -> Level:
    tx0, ty0, cols, rows = tile_range or level_range(
        array_bounds(src, src_transform), zoom
    )
    tile_m = 256 * pixel_size(zoom)
    dst = np.full((rows * 256, cols * 256), np.nan, dtype="float32")
    res = pixel_size(zoom)
    dst_transform = Affine(res, 0, -ORIGIN + tx0 * tile_m, 0, -res, ORIGIN - ty0 * tile_m)
    reproject(
        source=src,
        destination=dst,
        src_transform=src_transform,
        src_crs=LV95,
        src_nodata=np.nan,
        dst_transform=dst_transform,
        dst_crs=WEB_MERCATOR,
        dst_nodata=np.nan,
        resampling=Resampling.bilinear,
    )
    return Level(zoom, tx0, ty0, dst)


def mosaic_from_tifs(paths: list[Path]) -> tuple[np.ndarray, Affine]:
    """Merge swissALTI3D GeoTIFF tiles (LV95, LN02) into one array."""
    datasets = [rasterio.open(p) for p in paths]
    try:
        array, transform = merge(datasets, nodata=-9999, dtype="float32")
    finally:
        for ds in datasets:
            ds.close()
    data = array[0]
    data[data <= -9999] = np.nan
    return data, transform


def downsample(level: Level) -> Level:
    """Next coarser level: NaN-aware 2x2 mean. Pads one tile on a side when the
    tile origin is odd so parent tiles line up."""
    data = level.data
    pad_left = (level.tx0 % 2) * 256
    pad_top = (level.ty0 % 2) * 256
    width = data.shape[1] + pad_left
    height = data.shape[0] + pad_top
    pad_right = (-width) % 512
    pad_bottom = (-height) % 512
    data = np.pad(
        data,
        ((pad_top, pad_bottom), (pad_left, pad_right)),
        constant_values=np.nan,
    )
    blocks = data.reshape(data.shape[0] // 2, 2, data.shape[1] // 2, 2)
    with np.errstate(invalid="ignore"):
        coarse = np.nanmean(blocks, axis=(1, 3)).astype("float32")
    return Level(level.zoom - 1, level.tx0 // 2, level.ty0 // 2, coarse)


def tiles(level: Level, size: int):
    """Yield (z, x, y, block) for non-empty tiles of `size` px. A 512 px tile at
    zoom z is cut from the 256 px level at zoom z + 1."""
    step = size // 256
    zoom = level.zoom - (step - 1)
    data = level.data
    pad_left = (level.tx0 % step) * 256
    pad_top = (level.ty0 % step) * 256
    if pad_left or pad_top or data.shape[1] % size or data.shape[0] % size:
        width, height = data.shape[1] + pad_left, data.shape[0] + pad_top
        data = np.pad(
            data,
            ((pad_top, (-height) % size), (pad_left, (-width) % size)),
            constant_values=np.nan,
        )
    tx0, ty0 = level.tx0 // step, level.ty0 // step
    for row in range(data.shape[0] // size):
        for col in range(data.shape[1] // size):
            block = data[row * size : (row + 1) * size, col * size : (col + 1) * size]
            if np.isnan(block).all():
                continue
            yield zoom, tx0 + col, ty0 + row, block


def encode_terrarium(block: np.ndarray, fmt: str) -> bytes:
    data = block.astype("float64")
    if QUANT_M:
        # Round to a step far below the source accuracy: fewer distinct values,
        # much better lossless compression.
        data = np.round(data / QUANT_M) * QUANT_M
    v = np.where(np.isnan(block), NODATA_TERRARIUM, data) + 32768.0
    # Round once to the 1/256 m step, then split into bytes: a carry out of
    # blue propagates through green into red, so 255.99899 m becomes 256 m.
    units = np.round(v * 256).astype("int64")
    r = units // 65536
    g = (units // 256) % 256
    b = units % 256
    rgb = np.stack([r, g, b], axis=-1).clip(0, 255).astype("uint8")
    buf = io.BytesIO()
    img = Image.fromarray(rgb, "RGB")
    if fmt == "png":
        img.save(buf, "PNG", optimize=True)
    else:
        img.save(buf, "WEBP", lossless=True, quality=100, method=WEBP_METHOD)
    return buf.getvalue()


def encode_u16(block: np.ndarray, base: float) -> bytes:
    v = np.round((block - base) * U16_SCALE)
    v = np.where(np.isnan(block), NODATA_U16, v.clip(0, NODATA_U16 - 1))
    return zlib.compress(v.astype("<u2").tobytes(), 9)


@dataclass
class Variant:
    name: str
    size: int
    encoding: str  # terrarium-png | terrarium-webp | u16-deflate
    bytes_per_zoom: dict[int, int] = field(default_factory=dict)
    tiles_per_zoom: dict[int, int] = field(default_factory=dict)
    encode_seconds: float = 0.0


def build(
    zip_path: Path,
    name: str,
    max_zoom256: int,
    min_zoom256: int,
    out: Path,
    sizes=(256, 512),
    encodings=("terrarium-png", "terrarium-webp", "u16-deflate"),
    shore: list[Path] | None = None,
):
    t0 = time.perf_counter()
    src, src_transform = mosaic_from_zip(zip_path)
    finite = src[np.isfinite(src)]
    base = math.floor(float(finite.min()))
    print(
        f"mosaic {src.shape[1]}x{src.shape[0]} px, elevation {finite.min():.2f}"
        f"..{finite.max():.2f} m, {finite.size / 1e6:.1f} M cells with data,"
        f" {time.perf_counter() - t0:.1f} s"
    )

    t0 = time.perf_counter()
    if shore:
        # Lake bed wins wherever it has data; the terrain model fills the
        # shore ring (and reads as the water surface where the survey ends).
        land, land_transform = mosaic_from_tifs(shore)
        lb, sb = array_bounds(src, src_transform), array_bounds(land, land_transform)
        union = (min(lb[0], sb[0]), min(lb[1], sb[1]), max(lb[2], sb[2]), max(lb[3], sb[3]))
        tile_range = level_range(union, max_zoom256)
        bed = reproject_to_level(src, src_transform, max_zoom256, tile_range)
        del src
        ground = reproject_to_level(land, land_transform, max_zoom256, tile_range)
        del land
        merged = np.where(np.isnan(bed.data), ground.data, bed.data)
        del ground
        levels = [Level(bed.zoom, bed.tx0, bed.ty0, merged)]
        del bed
        print(f"shore: {len(shore)} terrain tiles merged")
    else:
        levels = [reproject_to_level(src, src_transform, max_zoom256)]
        del src
    while levels[-1].zoom > min_zoom256:
        levels.append(downsample(levels[-1]))
    print(f"pyramid z{min_zoom256}..z{max_zoom256} (256 px), {time.perf_counter() - t0:.1f} s")

    variants = [
        Variant(f"{name}-{size}-{enc}", size, enc)
        for size in sizes
        for enc in encodings
    ]
    out.mkdir(parents=True, exist_ok=True)
    lat_lon = None
    for variant in variants:
        entries = []
        t0 = time.perf_counter()
        for level in levels:
            if variant.size == 512 and level.zoom == min_zoom256:
                continue  # 512 px tiles at zoom z come from the 256 level at z + 1
            for z, x, y, block in tiles(level, variant.size):
                if variant.encoding == "u16-deflate":
                    data = encode_u16(block, base)
                else:
                    data = encode_terrarium(block, variant.encoding.split("-")[1])
                entries.append((zxy_to_tileid(z, x, y), data))
                variant.bytes_per_zoom[z] = variant.bytes_per_zoom.get(z, 0) + len(data)
                variant.tiles_per_zoom[z] = variant.tiles_per_zoom.get(z, 0) + 1
        variant.encode_seconds = time.perf_counter() - t0
        write_pmtiles(out / f"{variant.name}.pmtiles", entries, variant, levels, base)
        if lat_lon is None:
            lat_lon = bounds_lat_lon(levels[0])
    return variants, base, lat_lon


def bounds_lat_lon(level: Level) -> tuple[float, float, float, float]:
    tile_m = 256 * pixel_size(level.zoom)
    mx0 = -ORIGIN + level.tx0 * tile_m
    mx1 = mx0 + level.cols * tile_m
    my1 = ORIGIN - level.ty0 * tile_m
    my0 = my1 - level.rows * tile_m
    return transform_bounds(WEB_MERCATOR, CRS.from_epsg(4326), mx0, my0, mx1, my1)


def write_pmtiles(path: Path, entries, variant: Variant, levels, base: float):
    entries.sort(key=lambda e: e[0])
    west, south, east, north = bounds_lat_lon(levels[0])
    zooms = sorted(variant.tiles_per_zoom)
    tile_type = {
        "terrarium-png": TileType.PNG,
        "terrarium-webp": TileType.WEBP,
        "u16-deflate": TileType.UNKNOWN,
    }[variant.encoding]
    with open(path, "wb") as f:
        writer = Writer(f)
        for tile_id, data in entries:
            writer.write_tile(tile_id, data)
        writer.finalize(
            {
                "tile_type": tile_type,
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
                "encoding": variant.encoding,
                "tile_size": variant.size,
                "u16_base_m": base,
                "u16_scale": U16_SCALE,
                "attribution": "(c) swisstopo (swissBATHY3D, swissALTI3D)",
            },
        )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("zip", type=Path)
    parser.add_argument("--name", required=True)
    parser.add_argument("--max-zoom", type=int, default=17, help="finest zoom, 256 px tiles")
    parser.add_argument("--min-zoom", type=int, default=10, help="coarsest zoom, 256 px tiles")
    parser.add_argument("--out", type=Path, default=Path("build"))
    parser.add_argument("--sizes", default="256,512", help="tile sizes, e.g. 256")
    parser.add_argument(
        "--encodings",
        default="terrarium-png,terrarium-webp,u16-deflate",
        help="comma-separated subset",
    )
    parser.add_argument("--webp-method", type=int, default=6, help="0 fast .. 6 small")
    parser.add_argument(
        "--shore",
        type=Path,
        help="folder of swissALTI3D GeoTIFFs (fetch_swissalti3d.py) for the shore ring",
    )
    args = parser.parse_args()

    global WEBP_METHOD
    WEBP_METHOD = args.webp_method
    variants, base, bounds = build(
        args.zip,
        args.name,
        args.max_zoom,
        args.min_zoom,
        args.out,
        sizes=tuple(int(s) for s in args.sizes.split(",")),
        encodings=tuple(args.encodings.split(",")),
        shore=sorted(args.shore.glob("*.tif")) if args.shore else None,
    )
    report = {
        "water": args.name,
        "bounds_wgs84": bounds,
        "u16_base_m": base,
        "variants": [
            {
                "name": v.name,
                "tile_size": v.size,
                "encoding": v.encoding,
                "file_bytes": (args.out / f"{v.name}.pmtiles").stat().st_size,
                "encode_seconds": round(v.encode_seconds, 1),
                "tiles_per_zoom": v.tiles_per_zoom,
                "bytes_per_zoom": v.bytes_per_zoom,
            }
            for v in variants
        ],
    }
    (args.out / f"{args.name}-report.json").write_text(json.dumps(report, indent=2))
    for v in report["variants"]:
        print(
            f"{v['name']:<32} {v['file_bytes'] / 1e6:7.1f} MB  "
            f"{sum(v['tiles_per_zoom'].values()):6d} tiles  {v['encode_seconds']:6.1f} s"
        )


if __name__ == "__main__":
    main()
