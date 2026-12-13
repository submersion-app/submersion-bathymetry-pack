"""Estimate a lake's reference water level from swissALTI3D.

swissALTI3D models lake surfaces as flat areas at the water level of the
survey. Sampled only where swissBATHY3D has lake bed (a 25 m mask), the shore
tiles therefore show the water surface, and the level is the most common
0.1 m elevation bin there, searched from the deepest lake-bed cell to 20 m
above the highest one. Restricting to the lake matters for small lakes: around
Rotsee the flat land outnumbers the water surface.

The search starts at the deepest cell, not just below the highest one, because
some grids carry cells above the water: islands (St. Petersinsel in
Bielersee) and shore patches put the highest cell tens of metres above the
level, and a window anchored there missed the water surface entirely.

The lake bed data alone is not enough: swissBATHY3D stops short of the water
line (Walensee: highest bed cell 417.2 m, water level 419.0 m).

    python pipeline/water_level.py cache/<swissbathy3d zip> --shore cache/swissalti3d/<lake>
"""

from __future__ import annotations

import argparse
import json
import zipfile
from pathlib import Path

import numpy as np
import rasterio
from rasterio.windows import Window

BIN_M = 0.1
ABOVE_M = 20.0
CHUNK_ROWS = 512


def _datasets(zip_path: Path):
    names = [
        n for n in zipfile.ZipFile(zip_path).namelist() if n.lower().endswith(".asc")
    ]
    if not names:
        raise SystemExit(f"no .asc grid in {zip_path}")
    return [rasterio.open(f"/vsizip/{zip_path.as_posix()}/{n}") for n in names]


def _chunks(ds):
    for row in range(0, ds.height, CHUNK_ROWS):
        rows = min(CHUNK_ROWS, ds.height - row)
        a = ds.read(1, window=Window(0, row, ds.width, rows), masked=True)
        v = a.compressed()
        yield v[np.isfinite(v)]


def bed_range(zip_path: Path) -> tuple[float, float]:
    datasets = _datasets(zip_path)
    try:
        lo, hi = np.inf, -np.inf
        for ds in datasets:
            for c in _chunks(ds):
                if c.size:
                    lo, hi = min(lo, float(c.min())), max(hi, float(c.max()))
        if not np.isfinite(lo):
            raise SystemExit(f"no lake bed in {zip_path}")
        return lo, hi
    finally:
        for ds in datasets:
            ds.close()


def water_level(zip_path: Path, shore: list[Path]) -> dict:
    from build_water import MASK_M, LakeMask, open_lake

    bottom, top = bed_range(zip_path)
    lake = open_lake(zip_path)
    try:
        mask = LakeMask(lake)
    finally:
        for ds in lake:
            ds.close()
    edges = np.arange(bottom, top + ABOVE_M + BIN_M, BIN_M)
    hist = np.zeros(len(edges) - 1, dtype=np.int64)
    h, w = mask.wet.shape
    for path in shore:
        with rasterio.open(path) as ds:
            a = ds.read(1, masked=True)
            b = ds.bounds
            xs = b.left + (np.arange(ds.width) + 0.5) * ds.res[0]
            ys = b.top - (np.arange(ds.height) + 0.5) * ds.res[1]
            cols = ((xs - mask.left) // MASK_M).astype(int)
            rows = ((mask.top - ys) // MASK_M).astype(int)
            col_ok = (cols >= 0) & (cols < w)
            row_ok = (rows >= 0) & (rows < h)
            sel = np.zeros(a.shape, dtype=bool)
            sel[np.ix_(row_ok, col_ok)] = mask.wet[np.ix_(rows[row_ok], cols[col_ok])]
            sel &= ~np.ma.getmaskarray(a)
            values = a.data[sel]
            hist += np.histogram(values[np.isfinite(values)], bins=edges)[0]
    if hist.sum() == 0:
        raise SystemExit(f"no shore data near the lake level of {zip_path}")
    i = int(hist.argmax())
    share = float(hist[i]) / float(hist.sum())
    return {
        "waterLevelM": round(float(edges[i] + BIN_M / 2), 1),
        "bedTopM": round(top, 2),
        "modeShare": round(share, 3),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("zip", type=Path)
    parser.add_argument("--shore", type=Path, required=True, help="folder of swissALTI3D GeoTIFFs")
    args = parser.parse_args()
    print(json.dumps(water_level(args.zip, sorted(args.shore.glob("*.tif")))))


if __name__ == "__main__":
    main()
