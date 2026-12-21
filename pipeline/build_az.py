"""Build the crater lakes of the Azores from the regional lake bathymetry.

The Azores Government (SRAAC) publishes depth contours of its lakes,
surveyed about 2001 ("Batimetria das Lagoas", WFS layer
el-bat:EL.ContourLine_Batimetria_Lagoas, CC BY 4.0, depths in metres below
the water), and the lakes themselves with name and water surface elevation
in whole metres from the 1:25 000 map ("Lagoas", INSPIRE StandingWater,
CC BY 4.0). Both are geographic (PTRA08). Per lake with contours this script

1. assigns the contours that lie inside the lake polygon,
2. projects both to WGS84 / UTM (zone 25 for Flores and Corvo, 26 otherwise),
3. interpolates between the contours as build_no.py does (bands between
   neighbouring contours, the shore at 0 m),
4. writes lake bed elevation = published elevation - depth and builds at
   z15 without shore terrain: the Azores terrain models are not open.

    python pipeline/build_az.py --release v0 --list
    python pipeline/build_az.py --release v0
"""

from __future__ import annotations

import argparse
import io
import json
import subprocess
import sys
import urllib.request
import zipfile
from pathlib import Path

import numpy as np
import shapefile
from matplotlib.path import Path as MplPath
from rasterio.crs import CRS
from rasterio.warp import transform, transform_bounds
from scipy.ndimage import label

import build_no
from fetch_swisstopo import sha256_of
from outlines import MIN_AREA_M2, outline
from soundings import slug

HERE = Path(__file__).resolve().parent
CONFIG = json.loads((HERE / "waters_az.json").read_text("utf-8"))
SURVEY = CONFIG["survey"]
MAX_ZOOM = 15
MIN_CONTOURS = 3
ELEVATION_VALUES_M = 100.0  # contour values above this are bed elevations, not depths
LEVEL_RESOLUTION_M = 0.1  # contour depths rounded to this, so stray decimals add no bands
MIN_DEPTH_M = 0.5  # shallower contours are shore lines (0 m) and stray entries
MAX_DEPTH_M = 150.0  # deeper than any Azores lake: an entry error
NEAR_M = 50.0  # a line outside every polygon goes to a polygon this close
LEVEL_WARN_M = 3.0
SAMPLE = 20  # vertices of a contour tested against a lake polygon


def download(url: str, target: Path) -> None:
    # The regional GeoServer refuses Python's default user agent (HTTP 403).
    req = urllib.request.Request(url, headers={"User-Agent": "submersion-bathymetry-pack"})
    partial = target.with_name(target.name + ".part")
    with urllib.request.urlopen(req, timeout=600) as r, partial.open("wb") as f:
        while block := r.read(1 << 20):
            f.write(block)
    partial.replace(target)


def utm_for(lon: float) -> CRS:
    return CRS.from_epsg(32625 if lon < -30.0 else 32626)


def read_contours(path: Path) -> list[tuple[np.ndarray, float]]:
    """(lon/lat vertices of a line, depth) of every contour with a depth."""
    z = zipfile.ZipFile(path)
    base = next(n[:-4] for n in z.namelist() if n.endswith(".shp"))
    r = shapefile.Reader(shp=io.BytesIO(z.read(base + ".shp")), dbf=io.BytesIO(z.read(base + ".dbf")),
                         shx=io.BytesIO(z.read(base + ".shx")))
    names = [f[0] for f in r.fields[1:]]
    # The WFS 2.0 shapefile export writes geographic coordinates as lat/lon;
    # the Azores lie at positive latitudes and negative longitudes.
    swap = r.bbox[0] > 0 > r.bbox[1]
    out = []
    for sr in r.iterShapeRecords():
        d = dict(zip(names, sr.record))
        depth = d.get("propertyva")
        if depth is None or not sr.shape.points:
            continue
        pts = np.asarray(sr.shape.points)
        if swap:
            pts = pts[:, ::-1]
        starts = [*sr.shape.parts, len(pts)]
        for a, b in zip(starts, starts[1:]):
            if b - a >= 2:
                out.append((pts[a:b], float(depth)))
    return out


def lake_rings(geometry: dict) -> list[np.ndarray]:
    polys = geometry["coordinates"] if geometry["type"] == "MultiPolygon" else [geometry["coordinates"]]
    return [np.asarray(ring)[:, :2] for poly in polys for ring in poly]


def inside(rings: list[np.ndarray], pts: np.ndarray) -> np.ndarray:
    count = np.zeros(len(pts), dtype=int)
    for ring in rings:
        count += MplPath(ring).contains_points(pts)
    return count % 2 == 1


def distance_to_outline(pts: np.ndarray, ring: np.ndarray, mx: float, my: float) -> np.ndarray:
    """Metres from each point to the outline: to the nearest point of a segment,
    not to the nearest vertex, so the result does not depend on how densely the
    shore is digitised."""
    ax, ay = ring[None, :, 0] * mx, ring[None, :, 1] * my
    nxt = np.roll(ring, -1, axis=0)
    bx, by = nxt[None, :, 0] * mx, nxt[None, :, 1] * my
    px, py = pts[:, None, 0] * mx, pts[:, None, 1] * my
    abx, aby = bx - ax, by - ay
    length2 = abx * abx + aby * aby
    t = np.clip(((px - ax) * abx + (py - ay) * aby) / np.where(length2 == 0, 1.0, length2), 0.0, 1.0)
    dx, dy = px - (ax + t * abx), py - (ay + t * aby)
    return np.sqrt(dx * dx + dy * dy).min(axis=1)


def nearest_lake(sample: np.ndarray, rings_of: dict, boxes: dict):
    """The lake whose outline lies within NEAR_M of the line's sample, if any."""
    lat = float(np.mean(sample[:, 1]))
    mx, my = 111320.0 * np.cos(np.radians(lat)), 110540.0
    pad_x, pad_y = NEAR_M / mx, NEAR_M / my
    best, dist = None, NEAR_M
    for k, (x0, y0, x1, y1) in boxes.items():
        if sample[:, 0].max() < x0 - pad_x or sample[:, 0].min() > x1 + pad_x or \
           sample[:, 1].max() < y0 - pad_y or sample[:, 1].min() > y1 + pad_y:
            continue
        for ring in rings_of[k]:
            d = float(distance_to_outline(sample, ring, mx, my).min())
            if d < dist:
                best, dist = k, d
    return best


class Skip(Exception):
    pass


def build_lake(feature: dict, lines: list, lake_id: str, cache: Path, out: Path, sha: str) -> None:  # noqa: C901
    p = feature["properties"]
    rings_ll = lake_rings(feature["geometry"])
    level = p.get("elevation")
    level_method = "published-elevation-1-25000"
    values = np.array([d for _, d in lines])
    if np.median(values) > ELEVATION_VALUES_M:
        # Some lakes (Pico, Flores) carry bed elevations, not depths: the
        # highest contour is the shore line and gives the level. Values far
        # below the rest (0) are entry errors. These tops lie 8 to 11 m below
        # the map's whole-metre elevations, consistently on two islands, so
        # the survey's own level is kept and the difference reported.
        lines = [(a, d) for a, d in lines if d > ELEVATION_VALUES_M]
        top = max(d for _, d in lines)
        if level is not None and abs(top - level) > LEVEL_WARN_M:
            print(f"{lake_id}: highest contour {top:.2f} m against the map's {level} m", flush=True)
        lines = [(a, max(0.0, top - d)) for a, d in lines]
        level = round(top, 2)
        level_method = "highest-contour"
    else:
        lines = [(a, d) for a, d in lines if d <= MAX_DEPTH_M]
    # Depths to LEVEL_RESOLUTION_M; the near-zero lines (stray decimals such
    # as 0.049) are dropped, the outline is the shore line.
    lines = [(a, round(d / LEVEL_RESOLUTION_M) * LEVEL_RESOLUTION_M) for a, d in lines]
    lines = [(a, d) for a, d in lines if d >= MIN_DEPTH_M]
    if level is None:
        raise Skip("no published water surface elevation")
    if len(lines) < MIN_CONTOURS:
        raise Skip(f"{len(lines)} contours")
    lon0 = float(np.mean(rings_ll[0][:, 0]))
    crs = utm_for(lon0)

    def proj(a: np.ndarray) -> list:
        x, y = transform(CRS.from_epsg(4326), crs, a[:, 0].tolist(), a[:, 1].tolist())
        return list(zip(x, y))

    rings = [proj(r) for r in rings_ll]
    paths = [([proj(a)], d) for a, d in lines]
    grid, shape = build_no.grid_around(rings)
    lake = build_no.lake_mask(rings, grid, shape)
    parts, n = label(lake)
    if not n or np.bincount(parts.ravel())[1:].max() * build_no.GRID_M**2 < MIN_AREA_M2:
        raise Skip("lake smaller than the outline minimum")
    depth, levels = build_no.depth_grid(lake, build_no.contour_depth(paths, grid, shape))
    if len(levels) < 3:
        raise Skip(f"{len(levels) - 1} contour levels inside the lake polygon")
    grids = cache / "grids"
    grids.mkdir(parents=True, exist_ok=True)
    grid_zip = grids / f"{lake_id}.zip"
    build_no.SRC_CRS = crs  # write_grid_zip writes in this CRS
    build_no.write_grid_zip(grid_zip, float(level) - depth, grid)
    try:
        outline(grid_zip, crs)
    except SystemExit:
        raise Skip("no outline of 2 ha or more in the grid")
    subprocess.run(
        [sys.executable, str(HERE / "build_water.py"), str(grid_zip), "--name", lake_id, "--out", str(out),
         "--crs", crs.to_string(), "--max-zoom", str(MAX_ZOOM),
         "--attribution", CONFIG["sources"][0]["attribution"]],
        check=True,
    )
    steps = np.diff(levels[1:])
    interval = float(np.median(steps)) if len(steps) else None
    if interval is not None and interval < LEVEL_RESOLUTION_M:
        interval = None
    h, w = shape
    bounds = (grid.c, grid.f - h * build_no.GRID_M, grid.c + w * build_no.GRID_M, grid.f)
    info = {
        "id": lake_id,
        "name": p.get("text") or lake_id,
        "country": "PT",
        "sourceId": SURVEY["sourceId"],
        "bbox": [round(v, 5) for v in transform_bounds(crs, CRS.from_epsg(4326), *bounds)],
        "waterLevelM": float(level),
        "waterLevelMethod": level_method,
        "maxDepthM": round(float(np.nanmax(depth)), 1),
        "contours": len(lines),
        "localId": p.get("localid"),
        "sourceDatetime": SURVEY["surveyDatetime"],
        "bedSurvey": {
            "method": SURVEY["bedSurveyMethod"],
            "interpolated": True,
            **({"contourIntervalM": round(interval, 2)} if interval else {}),
        },
        "method": "published",
        "href": SURVEY["contoursWfs"],
        "sourceSha256": sha,
        "gridZip": grid_zip.as_posix(),
        "crs": crs.to_string(),
    }
    (out / f"{lake_id}-level.json").write_text(json.dumps(info, indent=2, ensure_ascii=False), "utf-8")
    print(f"{lake_id}: level {level} m ({level_method}), depth {info['maxDepthM']} m, {len(lines)} contours", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--release", required=True)
    parser.add_argument("--cache", type=Path, default=Path("cache/az"))
    parser.add_argument("--list", action="store_true")
    args = parser.parse_args()
    contours_zip = args.cache / "contours.zip"
    lakes_json = args.cache / "lakes.json"
    for url, target in ((SURVEY["contoursUrl"], contours_zip), (SURVEY["lakesUrl"], lakes_json)):
        if not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            download(url, target)
    lines = read_contours(contours_zip)
    lakes = json.loads(lakes_json.read_text("utf-8"))["features"]
    # Contours to lakes: a line belongs to the lake that holds most of a
    # sample of its vertices.
    owners: dict[str, list] = {}
    rings_of = {f["properties"]["localid"]: lake_rings(f["geometry"]) for f in lakes if f.get("geometry")}
    boxes = {k: (min(r[:, 0].min() for r in v), min(r[:, 1].min() for r in v),
                 max(r[:, 0].max() for r in v), max(r[:, 1].max() for r in v)) for k, v in rings_of.items()}
    unassigned = 0
    for pts, depth in lines:
        sample = pts[:: max(1, len(pts) // SAMPLE)]
        best, hits = None, 0
        for k, (x0, y0, x1, y1) in boxes.items():
            if sample[:, 0].max() < x0 or sample[:, 0].min() > x1 or sample[:, 1].max() < y0 or sample[:, 1].min() > y1:
                continue
            n = int(inside(rings_of[k], sample).sum())
            if n > hits:
                best, hits = k, n
        if best is None and depth <= ELEVATION_VALUES_M:
            # The 1:25 000 polygons are a little smaller than the surveyed
            # shore: a depth line just outside goes to the nearest polygon.
            # Elevation-valued lines just outside are terrain contours above
            # the water (Capitão: 778 to 784 m around a 779.5 m shore line).
            best = nearest_lake(sample, rings_of, boxes)
        if best is None:
            unassigned += 1
        else:
            owners.setdefault(best, []).append((pts, depth))
    print(f"contours: {len(lines)}, in {len(owners)} lakes, {unassigned} outside every lake polygon")
    out = Path("build") / args.release
    out.mkdir(parents=True, exist_ok=True)
    sha = sha256_of(contours_zip)
    for f in sorted(lakes, key=lambda f: f["properties"]["localid"]):
        k = f["properties"]["localid"]
        if k not in owners:
            continue
        lake_id = f"pt-{slug(f['properties'].get('text') or '') or 'lagoa'}-{slug(k)}"
        if args.list:
            depths = [d for _, d in owners[k]]
            print(f"{k}\t{lake_id}\t{f['properties'].get('text')}\t{len(owners[k])} contours\tmax {max(depths)} m\t"
                  f"elevation {f['properties'].get('elevation')}")
            continue
        try:
            build_lake(f, owners[k], lake_id, args.cache, out, sha)
        except build_no.Skip as reason:
            print(f"{lake_id}: {reason}, skipped", flush=True)
        except Skip as reason:
            print(f"{lake_id}: {reason}, skipped", flush=True)


if __name__ == "__main__":
    main()
