"""Build French lakes from the OFB lake soundings ("Bathymétrie plans d'eau").

The OFB (formerly Onema) publishes about 1.5 million raw echo soundings of
206 lakes and reservoirs, surveyed 2002 to 2013, as one tab-separated file
(WGS84, depth in metres, Licence Ouverte 2.0). There is no grid, no lake
outline and no water level. Per lake this script

1. reads its soundings and projects them to Lambert-93 (EPSG:2154),
2. takes the lake outline from IGN BD TOPO (WFS without a key): the water
   surfaces (layer surface_hydrographique) that hold the soundings, and
   name and kind from the lake (layer plan_d_eau) that holds most of them. Soundings outside them are
   dropped (the raw file places some points far from their lake), and so
   is lake surface farther than REACH_M from any sounding (river arms that
   were never surveyed),
3. drops depth outliers: a sounding far from the median of its neighbours,
4. triangulates the soundings with the shore line at depth 0 (see
   soundings.tin_depth) on a GRID_M grid,
5. takes the water level from IGN RGE ALTI over the lake surface (the
   Géoplateforme altimetry service, without a key): the median of points
   inside the outline, if most of them agree within LEVEL_TOLERANCE_M,
6. writes lake bed elevation = water level - depth, runs build_water.py
   without shore terrain, and writes a level file with "method": "published".

The depths refer to the water level on the survey day, which the data does
not give. On a natural lake that is close to the mean level; a reservoir can
have been metres higher or lower. bedSurvey says so for every water that BD
TOPO marks as a reservoir or whose name says it is one.

WFS and altimetry answers are cached under cache/fr, so a rebuild asks the
services again only for lakes it has not seen.

    python pipeline/build_fr.py --release v0 --list
    python pipeline/build_fr.py --release v0 --min-depth 20 --min-coverage 0.3
    python pipeline/build_fr.py --release v0 A4305683   # one lake (code_gene)
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import io
import json
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from datetime import datetime
from pathlib import Path

import numpy as np
import rasterio
from matplotlib.path import Path as MplPath
from rasterio.crs import CRS
from rasterio.features import rasterize
from rasterio.warp import transform, transform_bounds
from scipy.ndimage import binary_dilation, binary_erosion, label
from scipy.spatial import cKDTree

from fetch_swisstopo import sha256_of
from outlines import MIN_AREA_M2, outline
from soundings import download, grid_for, rings_of, slug, tin_depth

HERE = Path(__file__).resolve().parent
CONFIG = json.loads((HERE / "waters_fr.json").read_text("utf-8"))
SURVEY = CONFIG["survey"]
SRC_CRS = CRS.from_user_input(SURVEY["crs"])
TAB = "points_bathy_bruts_plans_d_eau_20161020.tab"

GRID_M = 2.5  # divides the 25 m coverage cells and the 10 m outline grid
GRID_ALIGN = 20
MAX_ZOOM = 16
COVERAGE_CELL_M = 25.0
CLUSTER_KM = 25.0  # soundings farther from the lake's median point are misplaced
SHORE_TOLERANCE_CELLS = 3  # soundings this close outside the outline are kept
REACH_M = 250.0  # lake surface kept only this close to a sounding (drops unsurveyed river arms)
MIN_SHARE = 0.005  # a water surface belongs to the lake if it holds this share of soundings
MIN_HELD = 20  # and at least this many
MARGIN_M = 500.0  # the grid reaches this far beyond the soundings
NEIGHBOURS = 10  # depth outlier test: nearest soundings within NEIGHBOUR_M
NEIGHBOUR_M = 30.0
OUTLIER_M = 3.0  # see depth_outliers()
OUTLIER_SHARE = 0.3
OUTLIER_MAD = 4.0
LEVEL_POINTS = 300  # altimetry points per lake (the service takes 5000 per request)
LEVEL_TOLERANCE_M = 0.25
LEVEL_MIN_SHARE = 0.5
WFS_PAGE = 500
WFS_MAX = 10_000
REQUEST_PAUSE_S = 0.3  # the Géoplateforme allows 5 requests per second
RESERVOIR_WORDS = ("BARRAGE", "RETENUE", "COMPLEXE")


# --- inputs ----------------------------------------------------------------------


def read_soundings(zip_path: Path) -> dict[str, dict]:
    """code_gene -> {name, lon, lat, depth, dates}; rows that do not parse
    and negative depths are dropped."""
    raw: dict[str, dict] = {}
    dropped = 0
    with zipfile.ZipFile(zip_path) as zf, zf.open(TAB) as f:
        text = io.TextIOWrapper(f, encoding="utf-8-sig", newline="")
        head = next(text).rstrip("\r\n").split("\t")
        if head[:1] != ["code_gene"] or head[3:6] != ["lon", "lat", "prof"]:
            raise SystemExit(f"{TAB}: unexpected columns {head}")
        for line in text:
            p = line.rstrip("\r\n").split("\t")
            try:
                lon, lat, depth = (float(v.replace(",", ".")) for v in p[3:6])
            except (ValueError, IndexError):
                dropped += 1
                continue
            if not (np.isfinite(lon) and np.isfinite(lat) and np.isfinite(depth)) or depth < 0:
                dropped += 1
                continue
            lake = raw.setdefault(p[0], {"name": p[1].strip(), "lon": [], "lat": [], "depth": [], "dates": set()})
            lake["lon"].append(lon)
            lake["lat"].append(lat)
            lake["depth"].append(depth)
            if p[2]:
                lake["dates"].add(p[2])
    if dropped:
        print(f"soundings: {dropped} rows dropped (unreadable or negative depth)")
    for lake in raw.values():
        for k in ("lon", "lat", "depth"):
            lake[k] = np.asarray(lake[k])
    return raw


def latest_date(dates: set[str]) -> str:
    days = []
    for d in dates:
        try:
            days.append(datetime.strptime(d, "%d/%m/%Y"))
        except ValueError:
            pass
    return max(days).strftime("%Y-%m-%dT00:00:00Z") if days else ""


def usable(answer, key: str, items: type | tuple = object) -> bool:
    """Whether a service answer holds a list under key whose entries are all of type items."""
    return isinstance(answer, dict) and isinstance(answer.get(key), list) \
        and all(isinstance(item, items) for item in answer[key])


def fetch_json(url: str, data: bytes | None = None, key: str = "", attempts: int = 4, items: type | tuple = object):
    """JSON answer of a service whose key holds a list whose entries are all
    of type items; retries busy servers and broken answers (also a null or
    mistyped key), and raises Skip when it never gets one."""
    for attempt in range(1, attempts + 1):
        req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"} if data else {})
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                answer = json.load(r)
            time.sleep(REQUEST_PAUSE_S)
            if not usable(answer, key, items):
                raise ValueError(f"answer without a list of the expected entries in {key!r}")
            return answer
        except urllib.error.HTTPError as e:
            if e.code != 429 and e.code < 500 or attempt == attempts:
                raise Skip(f"service answered HTTP {e.code}") from e
            try:
                wait = float(e.headers.get("Retry-After") or 5)
            except ValueError:  # an HTTP date instead of seconds
                wait = 5.0
            time.sleep(min(wait, 60.0) + 1)
        except (urllib.error.URLError, TimeoutError, OSError, ValueError, http.client.HTTPException) as e:
            # ValueError: not JSON (an XML exception report) or not the expected answer.
            if attempt == attempts:
                raise Skip(f"no usable answer from the service ({e})") from e
            time.sleep(5 * attempt)
    raise AssertionError("unreachable")


def cached(path: Path, fetch, check=None):
    """The answer stored at path, or a fresh one. An entry that is not JSON or
    that check rejects (cached before the checks existed) is fetched again."""
    if path.exists():
        try:
            answer = json.loads(path.read_text("utf-8"))
        except ValueError:
            answer = None
        if answer is not None and (check is None or check(answer)):
            return answer
    answer = fetch()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(answer), "utf-8")
    return answer


def bd_topo(layer: str, code: str, bounds, cache: Path) -> list[dict]:
    """BD TOPO features of a layer in a Lambert-93 box, as GeoJSON features,
    fetched in pages of WFS_PAGE (sorted, so pages do not overlap)."""
    box = ",".join(f"{v:.1f}" for v in bounds) + ",urn:ogc:def:crs:EPSG::2154"

    def fetch_all() -> dict:
        features: list[dict] = []
        while True:
            params = {
                "SERVICE": "WFS", "VERSION": "2.0.0", "REQUEST": "GetFeature", "TYPENAMES": layer,
                "OUTPUTFORMAT": "application/json", "SRSNAME": "EPSG:2154", "BBOX": box,
                "SORTBY": "cleabs", "COUNT": str(WFS_PAGE), "STARTINDEX": str(len(features)),
            }
            page = fetch_json(SURVEY["lakesWfs"] + "?" + urllib.parse.urlencode(params), key="features", items=dict)
            features += page["features"]
            if len(page["features"]) < WFS_PAGE:
                return {"features": features}
            if len(features) >= WFS_MAX:
                raise Skip(f"more than {WFS_MAX} BD TOPO features in the box")

    folder = "bdtopo" if layer == SURVEY["lakesLayer"] else slug(layer.split(":")[-1])
    key = hashlib.sha256(box.encode()).hexdigest()[:12]
    answer = cached(cache / folder / f"{slug(code)}-{key}.json", fetch_all, lambda a: usable(a, "features", dict))
    return [f for f in answer["features"] if f.get("geometry")]


def holders(features: list[dict], x, y) -> list[tuple[int, dict]]:
    """(soundings inside, feature) for every feature holding any of a
    sample of the soundings. Inside = in an odd number of rings."""
    step = max(1, len(x) // 2000)
    pts = np.column_stack([x[::step], y[::step]])
    out = []
    for f in features:
        inside = np.zeros(len(pts), dtype=int)
        for ring in rings_of(f["geometry"]):
            if len(ring) >= 3:
                inside += MplPath(np.asarray(ring)[:, :2]).contains_points(pts)
        n = int((inside % 2).sum())
        if n:
            out.append((n * step, f))
    return sorted(out, key=lambda t: -t[0])


def depth_outliers(x, y, depth) -> np.ndarray:
    """True where a sounding is far from the median of its neighbours: more
    than OUTLIER_M, OUTLIER_SHARE of that median, and OUTLIER_MAD robust
    standard deviations of the neighbours (on a steep wall, neighbours 30 m
    apart differ by metres)."""
    tree = cKDTree(np.column_stack([x, y]))
    dist, idx = tree.query(np.column_stack([x, y]), k=NEIGHBOURS + 1, distance_upper_bound=NEIGHBOUR_M)
    near = np.where(np.isfinite(dist[:, 1:]), depth[np.minimum(idx[:, 1:], len(depth) - 1)], np.nan)
    count = np.isfinite(near).sum(axis=1)
    enough = count >= 3
    med = np.zeros(len(depth))
    mad = np.zeros(len(depth))
    med[enough] = np.nanmedian(near[enough], axis=1)
    mad[enough] = np.nanmedian(np.abs(near[enough] - med[enough, None]), axis=1)
    limit = np.maximum.reduce([np.full(len(depth), OUTLIER_M), OUTLIER_SHARE * med, OUTLIER_MAD * 1.4826 * mad])
    return enough & (np.abs(depth - med) > limit)


def water_level(code: str, mask: np.ndarray, grid, cache: Path):
    """Median RGE ALTI height over the lake and the share of points within
    LEVEL_TOLERANCE_M of it, or None when the service has no height here."""
    inner = mask
    for erosion in (8, 2, 0):
        candidate = binary_erosion(mask, iterations=erosion) if erosion else mask
        if candidate.sum() >= 50:
            inner = candidate
            break
    r, c = np.nonzero(inner)
    pick = np.random.default_rng(0).choice(len(r), min(LEVEL_POINTS, len(r)), replace=False)
    xs = grid.c + (c[pick] + 0.5) * GRID_M
    ys = grid.f - (r[pick] + 0.5) * GRID_M
    lon, lat = transform(SRC_CRS, CRS.from_epsg(4326), xs, ys)
    body = json.dumps({
        "lon": "|".join(f"{v:.6f}" for v in lon), "lat": "|".join(f"{v:.6f}" for v in lat),
        "resource": SURVEY["altimetryResource"], "zonly": "true", "delimiter": "|",
    }).encode()
    # The key holds the points, so a changed outline asks again.
    key = hashlib.sha256(body).hexdigest()[:12]
    numbers = (int, float, type(None))
    answer = cached(cache / "level" / f"{slug(code)}-{key}.json",
                    lambda: fetch_json(SURVEY["altimetry"], body, key="elevations", items=numbers),
                    lambda a: usable(a, "elevations", numbers))
    z = np.asarray(answer["elevations"], dtype=float)
    z = z[z > -1000]  # -99999 outside the coverage
    if len(z) < 20:
        return None
    level = float(np.median(z))
    return round(level, 2), float(np.mean(np.abs(z - level) <= LEVEL_TOLERANCE_M))


def line_spacing(mask: np.ndarray, grid, x, y) -> int:
    """Gap between survey lines: twice the distance from a lake cell to its
    nearest sounding that 90 % of the lake stays within, in whole 10 m. The
    median would hide the gaps: soundings crowd along the shore and where
    zigzag lines meet, so most cells are close to one."""
    r, c = np.nonzero(mask)
    pick = np.random.default_rng(1).choice(len(r), min(5000, len(r)), replace=False)
    d, _ = cKDTree(np.column_stack([x, y])).query(
        np.column_stack([grid.c + (c[pick] + 0.5) * GRID_M, grid.f - (r[pick] + 0.5) * GRID_M]))
    return int(max(10, round(2 * float(np.percentile(d, 90)) / 10) * 10))


# --- one lake ----------------------------------------------------------------------


class Skip(Exception):
    pass


def prepare(code: str, lake: dict, cache: Path):
    """Soundings in Lambert-93 inside the lake, its water surfaces and the
    dropped counts; raises Skip with a reason.

    The outline comes from BD TOPO surface_hydrographique: a reservoir in a
    valley is mapped partly as a lake and partly as river surface, and only
    both together hold its soundings. Name and kind come from plan_d_eau."""
    x, y = (np.asarray(v) for v in transform(CRS.from_epsg(4326), SRC_CRS, lake["lon"], lake["lat"]))
    depth = lake["depth"]
    mx, my = np.median(x), np.median(y)
    near = np.hypot(x - mx, y - my) <= CLUSTER_KM * 1000
    q = lambda a, p: float(np.percentile(a[near], p))
    box = (q(x, 0.5) - MARGIN_M, q(y, 0.5) - MARGIN_M, q(x, 99.5) + MARGIN_M, q(y, 99.5) + MARGIN_M)
    total = int(near.sum())
    held = holders(bd_topo(SURVEY["surfacesLayer"], code, box, cache), x[near], y[near])
    surfaces = [f for n, f in held if n >= max(MIN_HELD, MIN_SHARE * total)]
    if not surfaces:
        raise Skip("no BD TOPO water surface holds its soundings")
    lakes = holders(bd_topo(SURVEY["lakesLayer"], code, box, cache), x[near], y[near])
    feature = lakes[0][1]["properties"] if lakes else {}
    geoms = [f["geometry"] for f in surfaces]
    # The grid covers the surfaces, but not farther than MARGIN_M beyond the
    # soundings: a river surface can run on for tens of kilometres.
    grid, shape = grid_for(geoms, GRID_M, GRID_ALIGN)
    left, top = max(grid.c, box[0]), min(grid.f, box[3])
    right, bottom = min(grid.c + shape[1] * GRID_M, box[2]), max(grid.f - shape[0] * GRID_M, box[1])
    grid, shape = grid_for([{"type": "Polygon", "coordinates": [[(left, bottom), (right, bottom), (right, top), (left, top)]]}],
                           GRID_M, GRID_ALIGN)
    mask = rasterize([(g, 1) for g in geoms], out_shape=shape, transform=grid, fill=0, dtype="uint8").astype(bool)
    keep_zone = binary_dilation(mask, iterations=SHORE_TOLERANCE_CELLS)
    col = np.floor((x - grid.c) / GRID_M).astype(np.int64)
    row = np.floor((grid.f - y) / GRID_M).astype(np.int64)
    inside = (col >= 0) & (row >= 0) & (col < shape[1]) & (row < shape[0])
    inside[inside] = keep_zone[row[inside], col[inside]]
    inside &= near  # the lookup box is rectangular: drop soundings beyond the radius
    outside = int((~inside).sum())
    x, y, depth = x[inside], y[inside], depth[inside]
    bad = depth_outliers(x, y, depth)
    x, y, depth = x[~bad], y[~bad], depth[~bad]
    if len(depth) < 10:
        raise Skip("fewer than 10 soundings inside the outline")
    shore = mask
    mask = mask & surveyed(mask, grid, x, y)
    return x, y, depth, surfaces, geoms, grid, shape, mask, outside, int(bad.sum()), feature, shore


def surveyed(mask: np.ndarray, grid, x, y) -> np.ndarray:
    """Cells within about REACH_M of a sounding, on 25 m blocks: an arm of
    the outline that was never surveyed would otherwise show as 0 m deep."""
    block = int(COVERAGE_CELL_M / GRID_M)
    h, w = mask.shape[0] // block, mask.shape[1] // block
    col = np.clip(((x - grid.c) / COVERAGE_CELL_M).astype(np.int64), 0, w - 1)
    row = np.clip(((grid.f - y) / COVERAGE_CELL_M).astype(np.int64), 0, h - 1)
    hit = np.zeros((h, w), dtype=bool)
    hit[row, col] = True
    n = int(REACH_M / COVERAGE_CELL_M)
    yy, xx = np.mgrid[-n : n + 1, -n : n + 1]
    near = binary_dilation(hit, structure=xx**2 + yy**2 <= n * n)
    return np.repeat(np.repeat(near, block, axis=0), block, axis=1)


def mask_coverage(mask: np.ndarray, grid, x, y) -> float:
    """Share of the 25 m blocks of the lake surface that hold a sounding
    (the surface as built: clipped to the box and the reach)."""
    block = int(COVERAGE_CELL_M / GRID_M)
    h, w = mask.shape[0] // block, mask.shape[1] // block
    lake = mask.reshape(h, block, w, block).any(axis=(1, 3))
    col = ((x - grid.c) / COVERAGE_CELL_M).astype(np.int64)
    row = ((grid.f - y) / COVERAGE_CELL_M).astype(np.int64)
    ok = (col >= 0) & (row >= 0) & (col < w) & (row < h)
    hit = np.zeros((h, w), dtype=bool)
    hit[row[ok], col[ok]] = True
    return float((hit & lake).sum() / lake.sum()) if lake.any() else 0.0


def display_name(ofb_name: str, feature: dict) -> str:
    name = (feature.get("toponyme") or "").strip()
    if name:
        return name
    words = ofb_name.lower().split()
    small = {"de", "du", "des", "la", "le", "les", "d", "l", "et"}
    return " ".join(w if i and w in small else w.capitalize() for i, w in enumerate(words))


def is_reservoir(ofb_name: str, feature: dict) -> bool:
    nature = (feature.get("nature") or "").lower()
    return nature.startswith(("retenue", "réservoir")) or ofb_name.upper().startswith(RESERVOIR_WORDS)


def build_lake(code, lake, lake_id, prepared, level, cache, out, sha):
    x, y, depth, polys, geoms, grid, shape, mask, outside, outliers, feature, shore = prepared
    parts, n = label(mask)
    largest = np.bincount(parts.ravel())[1:].max() * GRID_M**2 if n else 0.0
    if largest < MIN_AREA_M2:
        raise Skip(f"largest connected part {largest:.0f} m2, below {MIN_AREA_M2:.0f} m2")
    # The shore is the edge of the whole surface; where the reach cuts it,
    # cells beyond the soundings' hull stay empty instead of sloping to 0 m.
    d = tin_depth(mask, grid, x, y, depth, GRID_M, shore=shore)
    bed = np.where(np.isnan(d), -9999.0, level - d).astype("float32")
    grids = cache / "grids"
    grids.mkdir(parents=True, exist_ok=True)
    tif, grid_zip = grids / f"{lake_id}.tif", grids / f"{lake_id}.zip"
    with rasterio.open(
        tif, "w", driver="GTiff", width=shape[1], height=shape[0], count=1, dtype="float32",
        crs=SRC_CRS, transform=grid, nodata=-9999.0, compress="deflate", predictor=3, tiled=True,
    ) as ds:
        ds.write(bed, 1)
    with zipfile.ZipFile(grid_zip, "w", zipfile.ZIP_STORED) as zf:
        zf.write(tif, tif.name)
    tif.unlink()
    try:
        outline(grid_zip, SRC_CRS)
    except SystemExit:
        grid_zip.unlink()
        raise Skip("no outline of 2 ha or more in the grid")
    attribution = next(s["attribution"] for s in CONFIG["sources"] if s["id"] == SURVEY["sourceId"])
    subprocess.run(
        [sys.executable, str(HERE / "build_water.py"), str(grid_zip), "--name", lake_id, "--out", str(out),
         "--crs", SURVEY["crs"], "--max-zoom", str(MAX_ZOOM), "--attribution", attribution],
        check=True,
    )
    reservoir = is_reservoir(lake["name"], feature)
    method = SURVEY["bedSurvey"]["method"]
    if reservoir:
        method += ("; a reservoir: depths refer to the water level on the survey day, "
                   "which may differ by metres from the level given here")
    h, w = shape
    bounds = (grid.c, grid.f - h * GRID_M, grid.c + w * GRID_M, grid.f)
    info = {
        "id": lake_id,
        "name": display_name(lake["name"], feature),
        "country": "FR",
        "sourceId": SURVEY["sourceId"],
        "bbox": [round(v, 5) for v in transform_bounds(SRC_CRS, CRS.from_epsg(4326), *bounds)],
        "waterLevelM": level,
        "waterLevelMethod": "rge-alti-over-lake",
        "maxDepthM": round(float(depth.max()), 1),
        "soundings": int(len(depth)),
        "droppedOutside": outside,
        "droppedOutliers": outliers,
        "codeGene": code,
        "bdTopo": [f["properties"].get("cleabs") for f in polys],
        "bdTopoLake": feature.get("cleabs"),
        "reservoir": reservoir,
        "sourceDatetime": latest_date(lake["dates"]),
        "bedSurvey": {**SURVEY["bedSurvey"], "method": method, "lineSpacingM": line_spacing(mask, grid, x, y)},
        "method": "published",
        "href": SURVEY["soundingsUrl"],
        "sourceSha256": sha,
        "gridZip": grid_zip.as_posix(),
        "crs": SURVEY["crs"],
    }
    (out / f"{lake_id}-level.json").write_text(json.dumps(info, indent=2, ensure_ascii=False), "utf-8")
    print(f"{lake_id}: level {level} m, depth {info['maxDepthM']} m, {len(depth)} soundings "
          f"({outside} outside, {outliers} outliers dropped){', reservoir' if reservoir else ''}", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("lakes", nargs="*", help="lake codes (code_gene); default all that pass the filters")
    parser.add_argument("--release", required=True)
    parser.add_argument("--cache", type=Path, default=Path("cache/fr"))
    parser.add_argument("--min-depth", type=float, default=0.0)
    parser.add_argument("--min-coverage", type=float, default=0.0)
    parser.add_argument("--list", action="store_true", help="list the lakes with depth and coverage, then exit")
    args = parser.parse_args()

    zip_path = args.cache / "ofb" / SURVEY["soundingsFile"]
    if not zip_path.exists():
        zip_path.parent.mkdir(parents=True, exist_ok=True)
        print(f"{zip_path.name}: downloading", flush=True)
        download(SURVEY["soundingsUrl"], zip_path)
    print("reading soundings", flush=True)
    lakes = read_soundings(zip_path)

    # Ids: fr-<OFB name>-<code_gene>. The code keeps two lakes of one name
    # apart and the id stable (ids are part of the asset names).
    ids_of = {code: f"fr-{slug(lake['name']) or 'lac'}-{slug(code)}" for code, lake in lakes.items()}
    if len(set(ids_of.values())) != len(ids_of):
        raise SystemExit("duplicate lake ids")

    out = Path("build") / args.release
    out.mkdir(parents=True, exist_ok=True)
    sha = sha256_of(zip_path)
    for code, lake in sorted(lakes.items()):
        if args.lakes and code not in args.lakes:
            continue
        lake_id = ids_of[code]
        if not args.list and not args.lakes and float(lake["depth"].max()) < args.min_depth:
            continue
        if not args.list and (out / f"{lake_id}.pmtiles").exists() and (out / f"{lake_id}-level.json").exists():
            print(f"{lake_id}: built")
            continue
        try:
            prepared = prepare(code, lake, args.cache)
            x, y, depth, _polys, geoms = prepared[:5]
            max_depth = float(depth.max())
            cov = mask_coverage(prepared[7], prepared[5], x, y)
            if args.list:
                area = prepared[7].sum() * GRID_M**2 / 1e6
                print(f"{code}\t{lake_id}\t{display_name(lake['name'], prepared[10])}\t{max_depth:.1f} m\t"
                      f"{area:.2f} km2\tcoverage {cov:.2f}\toutside {prepared[8]}\toutliers {prepared[9]}", flush=True)
                continue
            if not args.lakes and (max_depth < args.min_depth or cov < args.min_coverage):
                continue
            result = water_level(code, prepared[7], prepared[5], args.cache)
            if result is None:
                raise Skip("no RGE ALTI height over the lake")
            level, share = result
            if share < LEVEL_MIN_SHARE:
                raise Skip(f"RGE ALTI not flat over the lake ({share:.0%} within {LEVEL_TOLERANCE_M} m of {level} m)")
            build_lake(code, lake, lake_id, prepared, level, args.cache, out, sha)
        except Skip as reason:
            print(f"{lake_id}: {reason}, skipped", flush=True)


if __name__ == "__main__":
    main()
