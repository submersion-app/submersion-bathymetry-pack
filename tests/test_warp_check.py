"""The datum shift of a build: LV95 beyond its area of use, and the check
that stops a build whose warp and point transform disagree."""

from __future__ import annotations

import zipfile

import numpy as np
import pytest
import rasterio
from rasterio.crs import CRS
from rasterio.transform import Affine
from rasterio.warp import transform

import build_water
import warp_check
from prototype import LV95, ORIGIN, WEB_MERCATOR, pixel_size
from warp_check import MAX_ERROR_M, check_blocks, warp_error_m

EPSG_2056 = CRS.from_epsg(2056)
WGS84 = CRS.from_epsg(4326)
SIZE = 4096
EVERYWHERE = (-np.inf, -np.inf, np.inf, np.inf)


def block_at(lon: float, lat: float, zoom: int = 17) -> Affine:
    """A block as build_water cuts it, centred on a point."""
    (x,), (y,) = transform(WGS84, WEB_MERCATOR, [lon], [lat])
    res = pixel_size(zoom)
    return Affine(res, 0, x - SIZE / 2 * res, 0, -res, y + SIZE / 2 * res)


# Rotsee, Lac Leman and Lago Maggiore, then the northern end of Lake
# Constance: the area of use of EPSG:2056 ends at 47.81 degrees north.
@pytest.mark.parametrize(
    "lon, lat", [(8.31, 47.07), (6.2, 46.3), (8.7, 46.0), (9.05, 47.80), (9.05, 47.82), (9.05, 48.0)]
)
def test_lv95_warps_to_the_right_place(lon, lat):
    assert warp_error_m(LV95, WEB_MERCATOR, block_at(lon, lat), SIZE, EVERYWHERE) < 0.01


@pytest.mark.parametrize("lon, lat", [(8.31, 47.07), (6.2, 46.3), (9.4, 47.6), (9.05, 47.82)])
def test_lv95_is_epsg_2056(lon, lat):
    """The written-out system gives the same coordinates as the EPSG code."""
    ours = transform(WGS84, LV95, [lon], [lat])
    theirs = transform(WGS84, EPSG_2056, [lon], [lat])
    assert np.allclose(ours, theirs, rtol=0, atol=1e-4)


def test_finds_a_warp_without_its_datum_shift():
    """The EPSG code alone lands about 180 m off north of 47.81 degrees."""
    error = warp_error_m(EPSG_2056, WEB_MERCATOR, block_at(9.05, 47.82), SIZE, EVERYWHERE)
    assert 100 < error < 250


def test_ignores_a_wrong_part_that_holds_no_data():
    t = block_at(9.05, 47.82)
    (_,), (north,) = transform(WGS84, EPSG_2056, [9.05], [47.805])
    south_only = (-np.inf, -np.inf, np.inf, north)
    assert warp_error_m(EPSG_2056, WEB_MERCATOR, t, SIZE, south_only) < 0.01


@pytest.mark.parametrize("zoom, side", [(17, 40), (16, 80), (15, 150), (14, 300)])
def test_a_lake_between_two_sampled_points_is_checked(zoom, side):
    """The points lie 50 m apart at z17 and 200 m at z15, where small lakes
    are built. The centre of a block is as far from a point as it gets."""
    t = block_at(9.05, 47.9, zoom)
    (east,), (north,) = transform(WGS84, EPSG_2056, [9.05], [47.9])
    lake = (east - side / 2, north - side / 2, east + side / 2, north + side / 2)
    assert 100 < warp_error_m(EPSG_2056, WEB_MERCATOR, t, SIZE, lake) < 250
    assert warp_error_m(LV95, WEB_MERCATOR, t, SIZE, lake) < 0.01


def test_a_block_without_data_has_no_error():
    assert warp_error_m(EPSG_2056, WEB_MERCATOR, block_at(9.05, 47.82), SIZE, (0, 0, 1, 1)) == 0


def test_a_point_the_warp_leaves_empty_is_an_error(monkeypatch):
    """The warp can be so far off that it samples outside the test grid."""
    monkeypatch.setattr(warp_check, "reproject", lambda **_: None)
    assert warp_error_m(LV95, WEB_MERCATOR, block_at(9.05, 47.5), SIZE, EVERYWHERE) == np.inf


def test_check_blocks_stops_the_build_and_says_where():
    good, bad = block_at(9.05, 47.6), block_at(9.05, 47.82)
    check_blocks(EPSG_2056, WEB_MERCATOR, [good], SIZE, EVERYWHERE)
    with pytest.raises(SystemExit) as stop:
        check_blocks(EPSG_2056, WEB_MERCATOR, [good, bad], SIZE, EVERYWHERE)
    message = str(stop.value)
    assert "EPSG:2056" in message and "47.8" in message and "9.0" in message


def lake_zip(folder, north: int = 1_298_000):
    """A flat 2 km lake bed around 47.81 degrees north, as two 1 km grids."""
    path = folder / "lake.zip"
    with zipfile.ZipFile(path, "w") as z:
        for i, top in enumerate((north, north - 1000)):
            tif = folder / f"bed{i}.tif"
            with rasterio.open(
                tif, "w", driver="GTiff", width=100, height=100, count=1, dtype="float32",
                nodata=-9999, transform=Affine(10, 0, 2_720_000, 0, -10, top),
            ) as ds:
                ds.write(np.full((1, 100, 100), 300 + i, dtype="float32"))
            z.write(tif, tif.name)
    return path


def test_build_has_no_gap_where_the_area_of_use_ends(tmp_path, monkeypatch):
    """Lake Constance, issue 23: a strip was missing along 47.81 north."""
    monkeypatch.setattr(build_water, "SRC_CRS", LV95)
    datasets = build_water.open_lake(lake_zip(tmp_path))
    dst = np.full((SIZE, SIZE), np.nan, dtype="float32")
    t = block_at(9.0465, 47.8125)
    try:
        assert build_water.read_into(datasets, dst, t, -9999)
    finally:
        for ds in datasets:
            ds.close()
    # Every 8th pixel: filled where the point transformation puts it on the
    # 1 x 2 km bed, empty elsewhere. Pixels within a cell of the edge are left out.
    at = np.arange(0, SIZE, 8)
    x, y = np.meshgrid(t.c + (at + 0.5) * t.a, t.f + (at + 0.5) * t.e)
    east, north = (np.array(v).reshape(x.shape) for v in transform(WEB_MERCATOR, EPSG_2056, x.ravel(), y.ravel()))
    inside = np.minimum.reduce([east - 2_720_000, 2_721_000 - east, north - 1_296_000, 1_298_000 - north])
    filled = np.isfinite(dst[np.ix_(at, at)])
    assert filled[inside > 10].all()
    assert not filled[inside < -10].any()


def test_build_stops_before_it_writes_when_the_system_is_wrong(tmp_path, monkeypatch):
    monkeypatch.setattr(build_water, "SRC_CRS", EPSG_2056)
    with pytest.raises(SystemExit, match="EPSG:2056"):
        build_water.build(lake_zip(tmp_path), "x", 17, 14, tmp_path, [])
    assert not list(tmp_path.glob("*.pmtiles*"))
    assert MAX_ERROR_M <= 1
