"""Build Finnish lakes from the Syke lake soundings ("luotauspisteet").

Syke publishes about 8 million echo soundings of about 1'900 survey areas
(EPSG:3067, CC BY 4.0), taken along survey lines some 50 to 100 m apart,
plus the depth-area polygons derived from them ("syvyysalue"), whose union
is the surveyed lake surface. There is no grid. Per survey area this script

1. takes the lake surface from the depth areas and the soundings inside it,
2. triangulates the soundings together with the shore line at depth 0
   (linear Delaunay, see tin_depth()) on a GRID_M grid,
3. takes the water level from Ranta10 (Syke's lake polygons from the
   topographic database of the National Land Survey, field korkeus_m),
   matched by lake number,
4. writes lake bed elevation = water level - depth and runs build_water.py
   without shore terrain (the National Land Survey's terrain model needs a
   registered API key),
5. writes a level file with "method": "published" for make_manifest.py.

Survey areas are filtered by maximum depth and by coverage, the share of
25 m cells of the lake surface that hold at least one sounding.

    python pipeline/build_fi.py --release v0 --list
    python pipeline/build_fi.py --release v0 --min-depth 20 --min-coverage 0.3
    python pipeline/build_fi.py --release v0 35.393.1.001.000   # one survey area
"""

from __future__ import annotations

import argparse
import json
import math
import re
import struct
import subprocess
import sys
import unicodedata
import urllib.request
import zipfile
from collections import defaultdict
from pathlib import Path

import numpy as np
import rasterio
import shapefile
from rasterio.crs import CRS
from rasterio.features import rasterize
from rasterio.transform import from_origin
from rasterio.warp import transform_bounds
from matplotlib.path import Path as MplPath
from scipy.interpolate import LinearNDInterpolator
from scipy.ndimage import binary_erosion, label

from fetch_swisstopo import sha256_of
from outlines import MIN_AREA_M2, outline

HERE = Path(__file__).resolve().parent
CONFIG = json.loads((HERE / "waters_fi.json").read_text("utf-8"))
SURVEY = CONFIG["survey"]
SRC_CRS = CRS.from_user_input(SURVEY["crs"])

GRID_M = 2.5  # divides the 25 m lake mask and the 10 m outline grid
GRID_ALIGN = 20  # cells (50 m): whole multiples of both
MAX_ZOOM = 16
COVERAGE_CELL_M = 25.0
LEVEL_SAMPLE = 500  # soundings tested against the Ranta10 polygons
MAX_DEPTH_M = 120.0  # deeper than any Finnish lake (Päijänne 95 m): an entry error
EVAL_CHUNK = 4_000_000  # cells interpolated at once, to bound memory on large areas


# --- inputs --------------------------------------------------------------------


def download(url: str, target: Path) -> None:
    partial = target.with_name(target.name + ".part")
    urllib.request.urlretrieve(url, partial)
    partial.replace(target)


def extracted(cache: Path, url: str) -> Path:
    """Download and extract a Syke zip once; returns the extraction folder."""
    z = cache / url.rsplit("/", 1)[-1]
    if not z.exists():
        cache.mkdir(parents=True, exist_ok=True)
        print(f"{z.name}: downloading", flush=True)
        download(url, z)
    folder = cache / z.stem
    done = folder / ".extracted"
    if not done.exists():
        with zipfile.ZipFile(z) as zf:
            zf.extractall(folder)
        done.touch()
    return folder


def shp_in(folder: Path) -> str:
    return str(next(folder.glob("*.shp")).with_suffix(""))


def read_dbf(path: Path, wanted: list[str]) -> tuple[dict[str, np.ndarray], np.ndarray]:
    """Some columns of a large DBF as numpy byte-string arrays, and the
    deletion flags of the records (pyshp would take minutes for 8 million)."""
    with path.open("rb") as f:
        head = f.read(32)
        n, hlen, rlen = struct.unpack("<IHH", head[4:12])
        fields = []
        while True:
            d = f.read(32)
            if d[0] == 0x0D:
                break
            fields.append((d[:11].split(b"\0")[0].decode(), d[16]))
        f.seek(hlen)
        data = f.read(n * rlen)
    if len(data) != n * rlen:
        raise SystemExit(f"{path}: {n} records announced, file is shorter")
    raw = np.frombuffer(data, dtype="u1").reshape(n, rlen)
    columns, off = {}, 1
    for name, size in fields:
        if name in wanted:
            columns[name] = np.ascontiguousarray(raw[:, off : off + size]).view(f"S{size}").ravel()
        off += size
    missing = set(wanted) - set(columns)
    if missing:
        raise SystemExit(f"{path}: no field {sorted(missing)}")
    return columns, raw[:, 0] == ord("*")


def to_float(column: np.ndarray) -> np.ndarray:
    """Numbers of a DBF column; blanks and malformed entries become NaN."""
    text = np.char.strip(column)
    try:
        return np.where(text == b"", b"nan", text).astype(float)
    except ValueError:
        def number(v: bytes) -> float:
            try:
                return float(v)
            except ValueError:
                return math.nan
        return np.array([number(v) for v in text], dtype=float)


def read_soundings(folder: Path):
    """x, y, depth and survey id of every valid sounding. The point
    shapefile is read with numpy (100-byte header, then 28 bytes per
    record), so its layout is checked first."""
    base = Path(shp_in(folder))
    shp = np.memmap(base.with_suffix(".shp"), dtype="u1", mode="r", offset=100)
    rec = np.dtype([("num", ">i4"), ("len", ">i4"), ("type", "<i4"), ("x", "<f8"), ("y", "<f8")])
    if len(shp) % rec.itemsize:
        raise SystemExit(f"{base}.shp: not a file of plain point records")
    pts = shp.view(rec)
    if not (pts["type"] == 1).all():
        raise SystemExit(f"{base}.shp: records other than plain points")
    columns, deleted = read_dbf(base.with_suffix(".dbf"), ["SyvMittaus", "Syvyys_m"])
    if len(deleted) != len(pts):
        raise SystemExit(f"{base}: {len(pts)} points but {len(deleted)} attribute records")
    depth = to_float(columns["Syvyys_m"])
    valid = ~deleted & np.isfinite(depth) & (depth >= 0) & (depth <= MAX_DEPTH_M)
    if not valid.all():
        print(f"soundings: {int((~valid).sum())} of {len(valid)} dropped (deleted, blank or implausible depth)")
    survey = np.char.strip(columns["SyvMittaus"])
    return np.asarray(pts["x"])[valid], np.asarray(pts["y"])[valid], depth[valid], survey[valid]


def read_areas(folder: Path) -> dict[str, dict]:
    """Survey areas: id -> {name, lake, indices of their depth polygons}."""
    r = shapefile.Reader(shp_in(folder), encoding="utf-8")
    fields = [f[0] for f in r.fields[1:]]
    areas: dict[str, dict] = {}
    for i, rec in enumerate(r.iterRecords()):
        d = dict(zip(fields, rec))
        sid = (d["SyvMittaus"] or "").strip()
        if not sid:
            continue
        a = areas.setdefault(sid, {"name": (d["SyvMitta_1"] or "").strip(), "lake": "", "indices": [], "area": 0.0})
        # Some areas lack the lake number; it is the survey id without its
        # last segment (35.393.1.001.000 -> 35.393.1.001).
        a["lake"] = a["lake"] or (d["JarviTunnu"] or "").strip() or sid.rsplit(".", 1)[0]
        a["indices"].append(i)
        a["area"] += float(d["Shape_STAr"] or 0)
    return areas, r


def read_levels(folder: Path) -> dict[str, list[tuple]]:
    """Ranta10 lakes: lake number -> [(rings, water level m)]. A large lake
    is split into parts with their own level; rings keeps each part's
    outline and islands for a point-in-polygon test."""
    r = shapefile.Reader(shp_in(folder), encoding="utf-8")
    fields = [f[0] for f in r.fields[1:]]
    k, h = fields.index("jarvitunnu"), fields.index("korkeus_m")
    levels = defaultdict(list)
    for sr in r.iterShapeRecords():
        lake, level = sr.record[k], sr.record[h]
        if lake and level is not None:
            pts, starts = sr.shape.points, [*sr.shape.parts, len(sr.shape.points)]
            rings = [MplPath(pts[a:b]) for a, b in zip(starts, starts[1:]) if b - a >= 3]
            levels[lake].append((rings, float(level)))
    return levels


def level_for(levels: dict, lake: str, x: np.ndarray, y: np.ndarray, lake_id: str):
    """Water level of the Ranta10 part that holds most of the soundings.
    A point is inside a part when an odd number of its rings (outline and
    islands) contain it. None when no part holds any sounding."""
    parts = levels.get(lake)
    if not parts:
        return None
    step = max(1, len(x) // LEVEL_SAMPLE)
    pts = np.column_stack([x[::step], y[::step]])
    votes = []
    for rings, level in parts:
        inside = np.zeros(len(pts), dtype=int)
        for ring in rings:
            inside += ring.contains_points(pts)
        votes.append((int((inside % 2).sum()), level))
    votes.sort(reverse=True)
    if votes[0][0] == 0:
        return None
    others = {lv for n, lv in votes[1:] if n and lv != votes[0][1]}
    if others:
        print(f"{lake_id}: soundings span Ranta10 parts with levels {sorted(others)}; "
              f"using {votes[0][1]} of the part holding most of them")
    return round(votes[0][1], 2)


# --- one survey area -------------------------------------------------------------


def slug(text: str) -> str:
    text = re.sub(r"\(.*?\)", "", text).replace("ß", "ss")
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def grid_for(polys):
    xs, ys = [], []
    for g in polys:
        rings = g["coordinates"] if g["type"] == "Polygon" else [r for p in g["coordinates"] for r in p]
        for ring in rings:
            a = np.asarray(ring)
            xs += [a[:, 0].min(), a[:, 0].max()]
            ys += [a[:, 1].min(), a[:, 1].max()]
    pad = 4 * GRID_M
    left = math.floor((min(xs) - pad) / GRID_M) * GRID_M
    top = math.ceil((max(ys) + pad) / GRID_M) * GRID_M
    w = int(math.ceil((max(xs) + pad - left) / GRID_M))
    h = int(math.ceil((top - (min(ys) - pad)) / GRID_M))
    w += -w % GRID_ALIGN
    h += -h % GRID_ALIGN
    return from_origin(left, top, GRID_M, GRID_M), (h, w)


def tin_depth(mask: np.ndarray, transform, x, y, depth) -> np.ndarray:
    """Linear Delaunay over the soundings plus shore cells at depth 0.
    Soundings are dense along the survey lines, so the triangles span the
    gaps between lines; unlike a harmonic fill, a sounding does not become a
    spike. Cells outside the hull of the vertices stay empty."""
    left, top = transform.c, transform.f
    # Every shore cell becomes a vertex: thinning them can leave one bank of
    # a narrow channel without one, and even a long shore adds only some
    # 10'000s of points to the soundings.
    er, ec = np.nonzero(mask & ~binary_erosion(mask))
    sx = left + (ec + 0.5) * GRID_M
    sy = top - (er + 0.5) * GRID_M
    f = LinearNDInterpolator(
        np.column_stack([np.concatenate([x, sx]), np.concatenate([y, sy])]),
        np.concatenate([depth, np.zeros(len(sx))]),
    )
    out = np.full(mask.shape, np.nan, dtype="float32")
    rows_per_chunk = max(1, EVAL_CHUNK // mask.shape[1])
    for r0 in range(0, mask.shape[0], rows_per_chunk):
        r, c = np.nonzero(mask[r0 : r0 + rows_per_chunk])
        r += r0
        out[r, c] = f(left + (c + 0.5) * GRID_M, top - (r + 0.5) * GRID_M)
    return out


def coverage(polys, x, y) -> float:
    """Share of the 25 m cells touching the lake that hold a sounding."""
    c = COVERAGE_CELL_M
    left, bottom = math.floor(x.min() / c) * c, math.floor(y.min() / c) * c
    for g in polys:
        rings = g["coordinates"] if g["type"] == "Polygon" else [r for p in g["coordinates"] for r in p]
        for ring in rings:
            a = np.asarray(ring)
            left, bottom = min(left, math.floor(a[:, 0].min() / c) * c), min(bottom, math.floor(a[:, 1].min() / c) * c)
    col = ((x - left) // c).astype(np.int64)
    row = ((y - bottom) // c).astype(np.int64)
    w, h = int(col.max()) + 1, int(row.max()) + 1
    for g in polys:
        rings = g["coordinates"] if g["type"] == "Polygon" else [r for p in g["coordinates"] for r in p]
        for ring in rings:
            a = np.asarray(ring)
            w = max(w, int((a[:, 0].max() - left) // c) + 1)
            h = max(h, int((a[:, 1].max() - bottom) // c) + 1)
    lake = rasterize([(g, 1) for g in polys], out_shape=(h, w), transform=from_origin(left, bottom + h * c, c, c),
                     fill=0, dtype="uint8", all_touched=True).astype(bool)
    hit = np.zeros((h, w), dtype=bool)
    hit[h - 1 - row, col] = True
    return float((hit & lake).sum() / lake.sum()) if lake.any() else 0.0


def build_area(sid, area, lake_id, reader, sel, soundings, level, cache, out, sha):
    x, y, depth = soundings[0][sel], soundings[1][sel], soundings[2][sel]
    polys = [reader.shape(i).__geo_interface__ for i in area["indices"]]
    transform, shape = grid_for(polys)
    mask = rasterize([(g, 1) for g in polys], out_shape=shape, transform=transform, fill=0, dtype="uint8").astype(bool)
    # outlines.py needs one connected part of at least MIN_AREA_M2; an area
    # of scattered small bays would stop it for the whole release.
    parts, n = label(mask)
    largest = np.bincount(parts.ravel())[1:].max() * GRID_M**2 if n else 0.0
    if largest < MIN_AREA_M2:
        print(f"{lake_id}: largest connected part {largest:.0f} m2, below {MIN_AREA_M2:.0f} m2, skipped")
        return
    d = tin_depth(mask, transform, x, y, depth)
    bed = np.where(np.isnan(d), -9999.0, level - d).astype("float32")
    grids = cache / "grids"
    grids.mkdir(parents=True, exist_ok=True)
    tif, grid_zip = grids / f"{lake_id}.tif", grids / f"{lake_id}.zip"
    with rasterio.open(
        tif, "w", driver="GTiff", width=shape[1], height=shape[0], count=1, dtype="float32",
        crs=SRC_CRS, transform=transform, nodata=-9999.0, compress="deflate", predictor=3, tiled=True,
    ) as ds:
        ds.write(bed, 1)
    with zipfile.ZipFile(grid_zip, "w", zipfile.ZIP_STORED) as zf:
        zf.write(tif, tif.name)
    tif.unlink()
    # outlines.py must find a lake in the grid (resampled to 10 m and sieved
    # at 2 ha), or it stops for the whole release: check it here.
    try:
        outline(grid_zip, SRC_CRS)
    except SystemExit:
        print(f"{lake_id}: no outline of 2 ha or more in the grid, skipped")
        grid_zip.unlink()
        return
    attribution = next(s["attribution"] for s in CONFIG["sources"] if s["id"] == SURVEY["sourceId"])
    subprocess.run(
        [sys.executable, str(HERE / "build_water.py"), str(grid_zip), "--name", lake_id, "--out", str(out),
         "--crs", SURVEY["crs"], "--max-zoom", str(MAX_ZOOM), "--attribution", attribution],
        check=True,
    )
    h, w = shape
    bounds = (transform.c, transform.f - h * GRID_M, transform.c + w * GRID_M, transform.f)
    info = {
        "id": lake_id,
        # A few areas have no name; the lake number is the next best label.
        "name": area["name"] or f"Järvi {area['lake']}",
        "country": "FI",
        "sourceId": SURVEY["sourceId"],
        "bbox": [round(v, 5) for v in transform_bounds(SRC_CRS, CRS.from_epsg(4326), *bounds)],
        "waterLevelM": level,
        "waterLevelMethod": "ranta10-korkeus",
        "maxDepthM": round(float(depth.max()), 1),
        "soundings": int(len(depth)),
        "surveyId": sid,
        "lakeNumber": area["lake"],
        # The soundings carry only a record change date, not the survey date.
        "sourceDatetime": "",
        "bedSurvey": SURVEY["bedSurvey"],
        "method": "published",
        "href": SURVEY["soundingsUrl"],
        "sourceSha256": sha,
        "gridZip": grid_zip.as_posix(),
        "crs": SURVEY["crs"],
    }
    (out / f"{lake_id}-level.json").write_text(json.dumps(info, indent=2, ensure_ascii=False), "utf-8")
    print(f"{lake_id}: level {level} m, depth {info['maxDepthM']} m, {len(depth)} soundings", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("surveys", nargs="*", help="survey ids (SyvMittaus); default all that pass the filters")
    parser.add_argument("--release", required=True)
    parser.add_argument("--cache", type=Path, default=Path("cache/fi"))
    parser.add_argument("--min-depth", type=float, default=0.0)
    parser.add_argument("--min-coverage", type=float, default=0.0)
    parser.add_argument("--list", action="store_true", help="list the survey areas with depth and coverage, then exit")
    parser.add_argument("--shard", default="0/1", help="i/n: every n-th survey area starting at i")
    args = parser.parse_args()

    shard, shards = (int(v) for v in args.shard.split("/"))
    urls = (SURVEY["soundingsUrl"], SURVEY["depthAreasUrl"], SURVEY["lakesUrl"])
    if shards > 1 and not all((args.cache / Path(u.rsplit("/", 1)[-1]).stem / ".extracted").exists() for u in urls):
        # Parallel shards would download and extract the same files at once.
        raise SystemExit("fill the cache first: run once without --shard (e.g. with --list)")
    soundings_dir = extracted(args.cache, SURVEY["soundingsUrl"])
    areas_dir = extracted(args.cache, SURVEY["depthAreasUrl"])
    lakes_dir = extracted(args.cache, SURVEY["lakesUrl"])
    print("reading soundings", flush=True)
    x, y, depth, survey = read_soundings(soundings_dir)
    order = np.argsort(survey, kind="stable")
    ids, starts = np.unique(survey[order], return_index=True)
    ends = np.append(starts[1:], len(order))
    groups = {i.decode("latin1"): order[s:e] for i, s, e in zip(ids, starts, ends)}
    areas, reader = read_areas(areas_dir)
    levels = read_levels(lakes_dir)

    # Ids: fi-<name>-<survey id>. The survey id is always appended, so an id
    # does not change when a later edition adds another area of that name
    # (ids are part of the asset names, see "Adding a source").
    ids_of = {sid: f"fi-{slug(a['name']) or 'lake'}-{sid.replace('.', '')}" for sid, a in areas.items()}
    if len(set(ids_of.values())) != len(ids_of):
        raise SystemExit("duplicate lake ids")

    out = Path("build") / args.release
    out.mkdir(parents=True, exist_ok=True)
    sha = sha256_of(args.cache / SURVEY["soundingsUrl"].rsplit("/", 1)[-1])
    for index, (sid, area) in enumerate(sorted(areas.items())):
        if index % shards != shard or (args.surveys and sid not in args.surveys):
            continue
        sel = groups.get(sid)
        if sel is None or len(sel) < 10:
            continue
        max_depth = float(depth[sel].max())
        lake_id = ids_of[sid]
        if not args.list and not args.surveys and max_depth < args.min_depth:
            continue
        cov = coverage([reader.shape(i).__geo_interface__ for i in area["indices"]], x[sel], y[sel])
        if args.list:
            print(f"{sid}\t{lake_id}\t{area['name']}\t{max_depth:.1f} m\t{area['area'] / 1e6:.2f} km2\tcoverage {cov:.2f}")
            continue
        if not args.surveys and (max_depth < args.min_depth or cov < args.min_coverage):
            continue
        if area["area"] < MIN_AREA_M2:
            continue
        if (out / f"{lake_id}.pmtiles").exists() and (out / f"{lake_id}-level.json").exists():
            print(f"{lake_id}: built")
            continue
        level = level_for(levels, area["lake"], x[sel], y[sel], lake_id)
        if level is None:
            print(f"{lake_id}: no Ranta10 part of lake {area['lake']} holds the soundings, skipped")
            continue
        build_area(sid, area, lake_id, reader, sel, (x, y, depth), level, args.cache, out, sha)


if __name__ == "__main__":
    main()
