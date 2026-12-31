"""Does a warp put the data where the reference systems say it belongs?

GDAL picks the transformation between two reference systems by location. Its
warp (rasterio's `reproject`) and its transformation of single points
(`rasterio.warp.transform`) can pick different ones: with the plain code
EPSG:2056 the warp leaves out the datum shift north of 47.81 degrees, where
that system's area of use ends, and puts the data about 180 m off. Nothing
fails, the lake only has a gap and a shifted shore (issue 23).

So a build compares the two on a coarse grid over every block before it
writes anything, and stops where they disagree. The remedy is a reference
system that states its datum shift, as prototype.LV95 does.

This finds a warp that disagrees with the point transformation. It does not
find a system that is wrong in both, which shifts a whole lake evenly.
"""

from __future__ import annotations

import numpy as np
from rasterio.crs import CRS
from rasterio.transform import Affine
from rasterio.warp import Resampling, reproject, transform

MAX_ERROR_M = 1.0  # in the source system; a missing datum shift is 50 m or more
SAMPLES = 64  # points compared per block edge
MARGIN_CELLS = 8  # source cells kept around the block


def _errors(src_crs: CRS, dst_crs: CRS, dst_transform: Affine, size: int, bounds):
    """Error in metres at every sampled point at the data, and the points."""
    # The products are written out: affine has the @ operator from version 3
    # on, and rasterio takes older versions too.
    t, step = dst_transform, size / SAMPLES
    coarse = Affine(t.a * step, t.b * step, t.c, t.d * step, t.e * step, t.f)
    cols, rows = np.meshgrid(np.arange(SAMPLES) + 0.5, np.arange(SAMPLES) + 0.5)
    x = coarse.a * cols + coarse.b * rows + coarse.c
    y = coarse.d * cols + coarse.e * rows + coarse.f
    east, north = (
        np.array(v).reshape(x.shape) for v in transform(dst_crs, src_crs, x.ravel(), y.ravel())
    )
    # The points around the data count too, up to one step away: a lake can
    # lie between them (they are 200 m apart at z15), and would pass unseen.
    reach = max(np.ptp(east), np.ptp(north)) / (SAMPLES - 1)
    left, bottom, right, top = bounds
    inside = (
        (east >= left - reach) & (east <= right + reach)
        & (north >= bottom - reach) & (north <= top + reach)
    )
    if not inside.any():
        return np.zeros(0), np.zeros(0), np.zeros(0)

    # Two grids that hold their own coordinates: warped, each pixel says
    # where the warp read it from. Bilinear resampling keeps a plane exact,
    # so the cells can be as coarse as the sampled points. The coordinates
    # are kept relative to the block, for the precision.
    e0, n0 = east.min(), north.max()
    cell = max(np.ptp(east), np.ptp(north)) / SAMPLES
    count = SAMPLES + 2 * MARGIN_CELLS + 1
    offset = (np.arange(count) - MARGIN_CELLS + 0.5) * cell
    src_transform = Affine(
        cell, 0, e0 - MARGIN_CELLS * cell, 0, -cell, n0 + MARGIN_CELLS * cell
    )
    read_from = []
    for source in np.meshgrid(offset, -offset):
        warped = np.full(x.shape, np.nan)
        reproject(
            source=source,
            destination=warped,
            src_transform=src_transform,
            src_crs=src_crs,
            src_nodata=np.nan,
            dst_transform=coarse,
            dst_crs=dst_crs,
            dst_nodata=np.nan,
            resampling=Resampling.bilinear,
            tolerance=0,  # no approximation: only the choice of transformation counts
        )
        read_from.append(warped)
    error = np.hypot(read_from[0] + e0 - east, read_from[1] + n0 - north)
    # Empty: the warp read from outside the grid, so it is farther off still.
    error[np.isnan(error)] = np.inf
    return error[inside], x[inside], y[inside]


def warp_error_m(src_crs: CRS, dst_crs: CRS, dst_transform: Affine, size: int, bounds) -> float:
    """The largest distance in metres between where `reproject` reads a
    pixel of the block and where `transform` puts that pixel. Only pixels
    inside `bounds` (of the data, in src_crs) or next to them count."""
    error, _, _ = _errors(src_crs, dst_crs, dst_transform, size, bounds)
    return float(error.max(initial=0.0))


def check_blocks(src_crs: CRS, dst_crs: CRS, transforms, size: int, bounds) -> None:
    """Stops the build when the warp of any block is off by over MAX_ERROR_M."""
    for t in transforms:
        error, x, y = _errors(src_crs, dst_crs, t, size, bounds)
        if error.max(initial=0.0) <= MAX_ERROR_M:
            continue
        worst = int(np.argmax(error))
        (lon,), (lat,) = transform(dst_crs, CRS.from_epsg(4326), [x[worst]], [y[worst]])
        raise SystemExit(
            f"the warp from {src_crs.to_string()} is {error[worst]:.0f} m off at "
            f"{lat:.4f} N, {lon:.4f} E, probably outside the area of use of that "
            "system. Nothing was built. Give the source system with its datum "
            "shift written out (docs/pipeline.md, Pitfalls)."
        )
