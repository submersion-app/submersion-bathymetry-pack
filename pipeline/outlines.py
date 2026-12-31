"""Write lake outlines (simplified polygons, WGS84) for a release.

The outline is where the lake bed grid has data: the grid of swissBATHY3D
(or another publisher's depth model) covers the lake surface and nothing
else, so its extent is the lake's shape. It is read at OUTLINE_M, specks
and pinholes smaller than MIN_AREA_M2 are removed, rings are simplified
with Douglas-Peucker to SIMPLIFY_M, then reprojected to WGS84 and rounded
to 1e-5 degrees (about 1 m).

Apps draw the outline as a thin overlay on a 2D map and test "is this dive
site in a lake" against it; the archive bbox is too coarse for both (a long
lake like Lago Maggiore covers a whole valley diagonally).

    python pipeline/outlines.py --release v0
        -> build/<release>/outlines.geojson, one Feature per water,
           id = the water's manifest id (ch-<lake>, at-<lake>)
"""

from __future__ import annotations

import argparse
import json
import math
import os
from pathlib import Path

import numpy as np
from rasterio.crs import CRS
from rasterio.features import shapes, sieve
from rasterio.transform import Affine
from rasterio.warp import transform_geom

from build_water import open_lake, union_bounds

OUTLINE_M = 10.0
MIN_AREA_M2 = 20_000.0  # 0.02 km2: drops specks and tiny holes
SIMPLIFY_M = 8.0
HERE = Path(__file__).resolve().parent


def lake_mask(datasets) -> tuple[np.ndarray, Affine]:
    """Cells with lake bed data at OUTLINE_M, and the grid's transform."""
    left, bottom, right, top = union_bounds(datasets)
    w = int(math.ceil((right - left) / OUTLINE_M))
    h = int(math.ceil((top - bottom) / OUTLINE_M))
    wet = np.zeros((h, w), dtype=np.uint8)
    for ds in datasets:
        # As many outline cells as the file is long, whatever its own cell
        # size: a whole number of 3 m cells per outline cell (Lake Constance)
        # gave 9 m cells placed 10 m apart, up to 110 m off at a file's end.
        # Round up: rounding down dropped the last strip of every source
        # file, and the lakes fell apart along the file seams.
        hh = max(1, math.ceil(ds.height * ds.res[1] / OUTLINE_M - 1e-6))
        ww = max(1, math.ceil(ds.width * ds.res[0] / OUTLINE_M - 1e-6))
        a = ds.read(1, out_shape=(hh, ww), masked=True)
        nodata = ds.nodata if ds.nodata is not None else -9999
        valid = ~np.ma.getmaskarray(a) & (a.filled(nodata) != nodata) & (a.filled(nodata) > -9000)
        col0 = int(round((ds.bounds.left - left) / OUTLINE_M))
        row0 = int(round((top - ds.bounds.top) / OUTLINE_M))
        hh, ww = min(hh, h - row0), min(ww, w - col0)
        wet[row0 : row0 + hh, col0 : col0 + ww] |= valid[:hh, :ww].astype(np.uint8)
    return wet, Affine(OUTLINE_M, 0, left, 0, -OUTLINE_M, top)


def simplify(ring: list, tolerance: float) -> list:
    """Douglas-Peucker on a closed ring (first point == last point)."""
    pts = np.asarray(ring, dtype=float)
    if len(pts) < 5:
        return ring
    keep = np.zeros(len(pts), dtype=bool)
    keep[0] = keep[-1] = True
    # Split the closed ring at its farthest point from the start, so the two
    # halves are open polylines.
    far = int(np.argmax(np.hypot(*(pts - pts[0]).T)))
    keep[far] = True
    stack = [(0, far), (far, len(pts) - 1)]
    while stack:
        i, j = stack.pop()
        if j <= i + 1:
            continue
        a, b = pts[i], pts[j]
        seg = b - a
        norm = math.hypot(*seg)
        mid = pts[i + 1 : j]
        if norm == 0:
            d = np.hypot(*(mid - a).T)
        else:
            d = np.abs(seg[0] * (mid[:, 1] - a[1]) - seg[1] * (mid[:, 0] - a[0])) / norm
        k = int(np.argmax(d))
        if d[k] > tolerance:
            keep[i + 1 + k] = True
            stack += [(i, i + 1 + k), (i + 1 + k, j)]
    out = pts[keep].tolist()
    return out if len(out) >= 4 else ring


def ring_area(ring: list) -> float:
    x, y = np.asarray(ring, dtype=float).T
    return abs(float(np.dot(x, np.roll(y, -1)) - np.dot(y, np.roll(x, -1)))) / 2


def outline(zip_path: Path, crs: CRS) -> dict:
    """MultiPolygon (GeoJSON geometry, WGS84) of the lake in zip_path."""
    datasets = open_lake(zip_path)
    try:
        wet, transform = lake_mask(datasets)
    finally:
        for ds in datasets:
            ds.close()
    min_cells = int(MIN_AREA_M2 / (OUTLINE_M * OUTLINE_M))
    wet = sieve(wet, size=min_cells, connectivity=8)
    polygons = []
    for geom, value in shapes(wet, mask=wet.astype(bool), transform=transform, connectivity=8):
        if value != 1:
            continue
        rings = [simplify(r, SIMPLIFY_M) for r in geom["coordinates"]]
        if ring_area(rings[0]) < MIN_AREA_M2:
            continue
        polygons.append([rings[0]] + [r for r in rings[1:] if ring_area(r) >= MIN_AREA_M2])
    if not polygons:
        raise SystemExit(f"no lake area in {zip_path}")
    geom = transform_geom(crs, CRS.from_epsg(4326), {"type": "MultiPolygon", "coordinates": polygons})
    geom["coordinates"] = [
        [[[round(x, 5), round(y, 5)] for x, y in ring] for ring in poly]
        for poly in geom["coordinates"]
    ]
    return geom


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--release", required=True)
    parser.add_argument("--cache", type=Path, default=Path("cache"))
    args = parser.parse_args()

    from make_manifest import NAMES  # noqa: PLC0415 (heavy imports only here)

    folder = Path("build") / args.release
    features = []
    for pm in sorted(folder.glob("ch-*.pmtiles")):
        lake = pm.stem.removeprefix("ch-")
        lake_zip = next(args.cache.glob(f"swissbathy3d_{lake}_*.zip"))
        geom = outline(lake_zip, CRS.from_epsg(2056))
        features.append(
            {"type": "Feature", "id": pm.stem, "properties": {"name": NAMES.get(lake, lake)}, "geometry": geom}
        )
        print(f"{lake}: {sum(len(r) for p in geom['coordinates'] for r in p)} points", flush=True)

    extra = json.loads((HERE / "waters_at.json").read_text("utf-8"))
    for water in extra["waters"]:
        if not (folder / f"{water['id']}.pmtiles").exists():
            continue
        lake_zip = args.cache / "at" / water["url"].rsplit("/", 1)[-1]
        geom = outline(lake_zip, CRS.from_string(water["crs"]))
        features.append(
            {"type": "Feature", "id": water["id"], "properties": {"name": water["name"]}, "geometry": geom}
        )
        print(f"{water['id']}: {sum(len(r) for p in geom['coordinates'] for r in p)} points", flush=True)

    # Danube sections (build_donau.py): the outline comes from the gridded
    # river bed the build wrote, named in the level file.
    donau = json.loads((HERE / "waters_donau.json").read_text("utf-8"))
    for water in donau["waters"]:
        level_file = folder / f"{water['id']}-level.json"
        if not (folder / f"{water['id']}.pmtiles").exists() or not level_file.exists():
            continue
        grid_zip = Path(json.loads(level_file.read_text("utf-8"))["gridZip"])
        geom = outline(grid_zip, CRS.from_string(water["crs"]))
        features.append(
            {"type": "Feature", "id": water["id"], "properties": {"name": water["name"]}, "geometry": geom}
        )
        print(f"{water['id']}: {sum(len(r) for p in geom['coordinates'] for r in p)} points", flush=True)

    # Other gridded waters (build_bb.py): the level file names the grid and
    # its CRS.
    done = {f["id"] for f in features}
    for level_file in sorted(folder.glob("*-level.json")):
        info = json.loads(level_file.read_text("utf-8"))
        if info.get("id") in done or "gridZip" not in info or "crs" not in info:
            continue
        if not (folder / f"{info['id']}.pmtiles").exists():
            continue
        geom = outline(Path(info["gridZip"]), CRS.from_string(info["crs"]))
        features.append(
            {"type": "Feature", "id": info["id"], "properties": {"name": info["name"]}, "geometry": geom}
        )
        print(f"{info['id']}: {sum(len(r) for p in geom['coordinates'] for r in p)} points", flush=True)

    out = folder / "outlines.geojson"
    # Temporary file plus atomic replace: a hard link staged by
    # make_manifest.py keeps the old bytes.
    tmp = out.with_name(out.name + ".tmp")
    tmp.write_text(
        json.dumps({"type": "FeatureCollection", "features": features}, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )
    os.replace(tmp, out)
    print(f"{len(features)} outlines -> {out} ({out.stat().st_size / 1e6:.2f} MB)")


if __name__ == "__main__":
    main()
