"""Check that the shore ring of every Mecklenburg-Vorpommern lake has data.

For each built lake, the cells within RING_M of the lake (at the 25 m grid of
the lake mask) must lie in a DGM1 tile with data. Lakes near the state border
lack the tiles of the neighbouring state (they do not exist); those are listed
with the share of the ring that is missing.

    python pipeline/check_mv_ring.py --release dev-mv [--cache cache/de_mv]
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import numpy as np
import rasterio
from scipy.ndimage import distance_transform_edt

from build_water import MASK_M, LakeMask, open_lake

RING_M = 900.0


def ring_coverage(grid_zip: Path, tiles: list[Path]) -> tuple[int, int]:
    """(ring cells, ring cells without DGM1 data) around the lake of grid_zip."""
    lake = open_lake(grid_zip)
    try:
        mask = LakeMask(lake)
    finally:
        for ds in lake:
            ds.close()
    # The mask only spans the lake: pad it by the ring, or the ring would be cut at its edge.
    pad = int(np.ceil(RING_M / MASK_M)) + 2
    wet = np.pad(mask.wet.astype(bool), pad)
    left, top = mask.left - pad * MASK_M, mask.top + pad * MASK_M
    near = distance_transform_edt(~wet) * MASK_M <= RING_M
    ring = near & ~wet
    h, w = wet.shape
    covered = np.zeros(wet.shape, dtype=bool)
    for path in tiles:
        with rasterio.open(path) as ds:
            b = ds.bounds
            c0, c1 = int(max((b.left - left) // MASK_M, 0)), int(min((b.right - left) // MASK_M + 1, w))
            r0, r1 = int(max((top - b.top) // MASK_M, 0)), int(min((top - b.bottom) // MASK_M + 1, h))
            if c0 >= c1 or r0 >= r1:
                continue
            xs = left + (np.arange(c0, c1) + 0.5) * MASK_M
            ys = top - (np.arange(r0, r1) + 0.5) * MASK_M
            cols = np.clip(((xs - b.left) / ds.res[0]).astype(int), 0, ds.width - 1)
            rows = np.clip(((b.top - ys) / ds.res[1]).astype(int), 0, ds.height - 1)
            inside = ((xs >= b.left) & (xs < b.right))[None, :] & ((ys > b.bottom) & (ys <= b.top))[:, None]
            data = ds.read(1, masked=True)
            valid = ~np.ma.getmaskarray(data[np.ix_(rows, cols)])
            covered[r0:r1, c0:c1] |= inside & valid
    return int(ring.sum()), int((ring & ~covered).sum())


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--release", required=True)
    parser.add_argument("--cache", type=Path, default=Path("cache/de_mv"))
    args = parser.parse_args()
    total = bad = 0
    for level_file in sorted((Path("build") / args.release).glob("de-mv-*-level.json")):
        info = json.loads(level_file.read_text("utf-8"))
        tiles = sorted((args.cache / "shore" / info["id"]).glob("*.tif"))
        cells, missing = ring_coverage(Path(info["gridZip"]), tiles)
        total += 1
        if missing:
            bad += 1
            print(f"{info['id']}: {missing} of {cells} ring cells without data ({100 * missing / cells:.1f} %)")
    print(f"{total} lakes checked, {total - bad} with a complete {RING_M:.0f} m ring, {bad} incomplete")


if __name__ == "__main__":
    main()
