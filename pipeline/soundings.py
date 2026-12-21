"""Shared steps for waters published as echo soundings without a grid
(build_fi.py, build_fr.py): ids, the grid around a lake, the triangulation of
the soundings with the shore at depth 0, and the survey coverage.

Coordinates are metres of a projected CRS; polygons are GeoJSON-like dicts
in that CRS.
"""

from __future__ import annotations

import math
import re
import unicodedata
import urllib.request
from pathlib import Path

import numpy as np
from rasterio.features import rasterize
from rasterio.transform import from_origin
from scipy.interpolate import LinearNDInterpolator
from scipy.ndimage import binary_erosion

EVAL_CHUNK = 4_000_000  # cells interpolated at once, to bound memory on large areas


def download(url: str, target: Path) -> None:
    partial = target.with_name(target.name + ".part")
    urllib.request.urlretrieve(url, partial)
    partial.replace(target)


def slug(text: str) -> str:
    text = re.sub(r"\(.*?\)", "", text).replace("ß", "ss")
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def rings_of(g: dict) -> list:
    return g["coordinates"] if g["type"] == "Polygon" else [r for p in g["coordinates"] for r in p]


def grid_for(polys, grid_m: float, align: int):
    """Transform and shape of a grid of grid_m cells around the polygons,
    padded by four cells and grown to whole multiples of align cells."""
    xs, ys = [], []
    for g in polys:
        for ring in rings_of(g):
            a = np.asarray(ring)
            xs += [a[:, 0].min(), a[:, 0].max()]
            ys += [a[:, 1].min(), a[:, 1].max()]
    pad = 4 * grid_m
    left = math.floor((min(xs) - pad) / grid_m) * grid_m
    top = math.ceil((max(ys) + pad) / grid_m) * grid_m
    w = int(math.ceil((max(xs) + pad - left) / grid_m))
    h = int(math.ceil((top - (min(ys) - pad)) / grid_m))
    w += -w % align
    h += -h % align
    return from_origin(left, top, grid_m, grid_m), (h, w)


def tin_depth(mask: np.ndarray, transform, x, y, depth, grid_m: float, shore: np.ndarray | None = None) -> np.ndarray:
    """Linear Delaunay over the soundings plus shore cells at depth 0, on
    the cells of mask. Soundings are dense along the survey lines, so the
    triangles span the gaps between lines; unlike a harmonic fill, a
    sounding does not become a spike. Cells outside the hull of the
    vertices stay empty.

    shore is the full lake surface when mask is only part of it: its edge
    is the shore, and the grid border does not count as one. Without it the
    edge of mask is the shore."""
    left, top = transform.c, transform.f
    # Every shore cell becomes a vertex: thinning them can leave one bank of
    # a narrow channel without one, and even a long shore adds only some
    # 10'000s of points to the soundings.
    edge = mask & ~binary_erosion(mask) if shore is None else shore & ~binary_erosion(shore, border_value=1)
    er, ec = np.nonzero(edge)
    sx = left + (ec + 0.5) * grid_m
    sy = top - (er + 0.5) * grid_m
    f = LinearNDInterpolator(
        np.column_stack([np.concatenate([x, sx]), np.concatenate([y, sy])]),
        np.concatenate([depth, np.zeros(len(sx))]),
    )
    out = np.full(mask.shape, np.nan, dtype="float32")
    rows_per_chunk = max(1, EVAL_CHUNK // mask.shape[1])
    for r0 in range(0, mask.shape[0], rows_per_chunk):
        r, c = np.nonzero(mask[r0 : r0 + rows_per_chunk])
        r += r0
        out[r, c] = f(left + (c + 0.5) * grid_m, top - (r + 0.5) * grid_m)
    return out


def coverage(polys, x, y, cell_m: float) -> float:
    """Share of the cell_m cells touching the lake that hold a sounding."""
    c = cell_m
    left, bottom = math.floor(x.min() / c) * c, math.floor(y.min() / c) * c
    for g in polys:
        for ring in rings_of(g):
            a = np.asarray(ring)
            left, bottom = min(left, math.floor(a[:, 0].min() / c) * c), min(bottom, math.floor(a[:, 1].min() / c) * c)
    col = ((x - left) // c).astype(np.int64)
    row = ((y - bottom) // c).astype(np.int64)
    w, h = int(col.max()) + 1, int(row.max()) + 1
    for g in polys:
        for ring in rings_of(g):
            a = np.asarray(ring)
            w = max(w, int((a[:, 0].max() - left) // c) + 1)
            h = max(h, int((a[:, 1].max() - bottom) // c) + 1)
    lake = rasterize([(g, 1) for g in polys], out_shape=(h, w), transform=from_origin(left, bottom + h * c, c, c),
                     fill=0, dtype="uint8", all_touched=True).astype(bool)
    hit = np.zeros((h, w), dtype=bool)
    hit[h - 1 - row, col] = True
    return float((hit & lake).sum() / lake.sum()) if lake.any() else 0.0
