"""The mask an outline is drawn from: every grid file in its own place."""

from __future__ import annotations

import math

import numpy as np
import pytest
import rasterio
from rasterio.transform import Affine

import outlines


@pytest.fixture
def grid(tmp_path):
    """Opens a one-band grid file that has data where wet is true."""

    def make(left: float, top: float, cell: float, wet: np.ndarray):
        path = tmp_path / f"{left}_{top}.tif"
        with rasterio.open(
            path, "w", driver="GTiff", width=wet.shape[1], height=wet.shape[0], count=1,
            dtype="float32", nodata=-9999, transform=Affine(cell, 0, left, 0, -cell, top),
        ) as ds:
            ds.write(np.where(wet, 400, -9999).astype("float32"), 1)
        return rasterio.open(path)

    return make


def mask_of(datasets):
    try:
        return outlines.lake_mask(datasets)
    finally:
        for ds in datasets:
            ds.close()


@pytest.mark.parametrize("cell", [0.5, 1, 2, 3, 4, 5, 10])
def test_a_shore_inside_a_file_stays_where_it_is(grid, cell):
    """Lake Constance is on a 3 m grid: its files came out 11 % too large,
    up to 110 m at the far edge."""
    n = round(1200 / cell)
    wet = np.zeros((n, n), dtype=bool)
    wet[: round(900 / cell), : round(600 / cell)] = True
    mask, transform = mask_of([grid(2_700_000, 1_280_000, cell, wet)])
    assert (transform.c, transform.f, transform.a) == (2_700_000, 1_280_000, 10)
    assert mask.shape == (120, 120)
    rows, cols = np.nonzero(mask)
    assert abs((cols.max() + 1) * 10 - 600) <= 10
    assert abs((rows.max() + 1) * 10 - 900) <= 10


def test_files_side_by_side_leave_no_seam_and_do_not_overlap(grid):
    """999 m files of 3 m cells, as Lake Constance has them: the second is
    dry, so the wet one must end where it ends."""
    n = 333
    files = [
        grid(2_700_000, 1_280_000, 3, np.ones((n, n), dtype=bool)),
        grid(2_700_999, 1_280_000, 3, np.ones((n, n), dtype=bool)),
        grid(2_701_998, 1_280_000, 3, np.zeros((n, n), dtype=bool)),
    ]
    mask, _ = mask_of(files)
    row = mask[50]
    assert row[:199].all()
    assert not row[201:].any()


@pytest.mark.parametrize("cell", [0.5, 1, 2, 2.5, 5, 10])
def test_cells_that_divide_the_outline_step_are_read_as_before(grid, cell):
    """The outlines of the other lakes must not change."""
    n = round(1000 / cell) + 1  # one cell more than whole steps
    step = round(outlines.OUTLINE_M / cell)
    wet = np.random.default_rng(7).random((n, n)) > 0.5
    ds = grid(0, 0, cell, wet)
    before = ds.read(1, out_shape=(math.ceil(n / step), math.ceil(n / step))) > -9000
    mask, _ = mask_of([ds])
    assert np.array_equal(mask.astype(bool), before)
