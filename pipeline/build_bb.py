"""Build the lakes of the Brandenburg lake survey ("Seenvermessung").

The Landesamt für Umwelt Brandenburg publishes about 250 surveyed lakes as
one shapefile of depth-band polygons (EPSG:25833): every polygon carries
SPOT, the depth at its outer edge (0 at the shore line), and covers the band
down to the next deeper polygon. There is no grid, so this script

1. groups the polygons by lake (SEE_KZ and name),
2. rasterises the bands of one lake at GRID_M and interpolates the depth
   between the band edges (see interpolate()),
3. fetches the 1 km DGM1 tiles of the Landesvermessung (LGB) around the
   lake, stores them deflate-compressed with a uniform CRS (some tiles
   declare EPSG:25833 + DHHN2016, others only EPSG:25833, and rasterio
   refuses to merge them), and reads the water level as the most common
   0.1 m bin of DGM1 over the lake (lidar sees the water surface),
4. writes lake bed elevation = water level - depth as a GeoTIFF and runs
   build_water.py with the DGM1 tiles as shore terrain,
5. writes a level file with "method": "published" for make_manifest.py.

    python pipeline/build_bb.py --release v0                  # every lake
    python pipeline/build_bb.py --release v0 --min-depth 10   # lakes >= 10 m
    python pipeline/build_bb.py --release v0 de-helenesee de-stechlinsee-gr

Downloads go to cache/de/bb/; a lake whose archive and level file exist is
skipped, so an interrupted run resumes.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import subprocess
import sys
import time
import unicodedata
import urllib.error
import urllib.request
import zipfile
from collections import defaultdict
from pathlib import Path

import numpy as np
import rasterio
import rasterio.errors
import shapefile
from rasterio.crs import CRS
from rasterio.features import rasterize
from rasterio.transform import from_origin
from rasterio.warp import transform_bounds
from scipy.ndimage import binary_dilation, distance_transform_edt, label, maximum

from build_water import MASK_M, LakeMask, open_lake
from outlines import MIN_AREA_M2
from fetch_swisstopo import sha256_of

HERE = Path(__file__).resolve().parent
CONFIG = json.loads((HERE / "waters_de_bb.json").read_text("utf-8"))
SURVEY = CONFIG["survey"]
SRC_CRS = CRS.from_user_input(SURVEY["crs"])

# Interpolated grid; survey lines lie about 50 m apart. It must divide
# build_water.MASK_M (25 m) and outlines.OUTLINE_M (10 m): both read the grid
# in whole-cell steps, and 2 m gave round(12.5) = 12, a mask stretched by 4 %.
GRID_M = 2.5
GRID_ALIGN = 20  # cells; 50 m, a multiple of both 25 m and 10 m
MAX_ZOOM = 16  # about 1.5 m per pixel at 52 degrees north
SHORE_PAD_M = 1100.0  # DGM1 tiles fetched around the lake (shore ring 1 km)
LEVEL_BIN_M = 0.1
MIN_MODE_SHARE = 0.5  # below this the DGM1 level is not trusted
DOWNLOAD_ATTEMPTS = 4  # network hiccups on the LGB server cut downloads short


# --- survey ------------------------------------------------------------------


def slug(text: str) -> str:
    text = text.replace("ß", "ss")
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def read_survey(shp: Path) -> dict[str, dict]:
    """Lakes of the survey: id -> {name, see_kz, records, indices}."""
    r = shapefile.Reader(str(shp), encoding="utf-8")
    fields = [f[0] for f in r.fields[1:]]
    groups: dict[tuple, dict] = {}
    for i, rec in enumerate(r.iterRecords()):
        d = dict(zip(fields, rec))
        key = (d["SEE_KZ"], d["SEENAME"])
        g = groups.setdefault(key, {"name": d["SEENAME"], "see_kz": d["SEE_KZ"], "records": [], "indices": []})
        g["records"].append(d)
        g["indices"].append(i)
    # Names repeat (several "Haussee"); those get the lake number appended.
    count = defaultdict(int)
    for g in groups.values():
        count[slug(g["name"])] += 1
    lakes = {}
    for key in sorted(groups, key=lambda k: (str(k[0]), str(k[1]))):
        g = groups[key]
        base = "de-" + slug(g["name"])
        lake_id = base if count[slug(g["name"])] == 1 else f"{base}-{g['see_kz'] or 'x'}"
        if lake_id in lakes:
            raise SystemExit(f"two survey groups map to the id {lake_id}: {key}")
        lakes[lake_id] = g
    return lakes


def lake_area_m2(lake: dict) -> float:
    return sum(float(d.get("SHAPE_AREA") or 0) for d in lake["records"])


def lake_depth_m(lake: dict) -> float:
    return max(-float(d["SPOT"]) for d in lake["records"] if d.get("SPOT") is not None)


def survey_datetime(records: list[dict]) -> str:
    """Latest survey date as ISO 8601: VERM_DATE is TT.MM.JJJJ, JJJJ or JJJJ-JJJJ."""
    best = ""
    for d in records:
        v = (d.get("VERM_DATE") or "").strip()
        if m := re.fullmatch(r"(\d{2})\.(\d{2})\.(\d{4})", v):
            iso = f"{m[3]}-{m[2]}-{m[1]}T00:00:00Z"
        elif m := re.search(r"(\d{4})$", v):
            iso = f"{m[1]}-01-01T00:00:00Z"
        else:
            continue
        best = max(best, iso)
    return best


# --- interpolation -----------------------------------------------------------


def interpolate(
    bands: np.ndarray, levels: list[float], res: float, full_pit_band: int | None = None
) -> np.ndarray:
    """Depth grid from band indices (-1 outside the lake).

    A pixel in band i lies between the contour towards shallower water
    (depth levels[i]) and the contour towards deeper water (levels[i + 1]):
        depth = d_i + (d_next - d_i) * d_out / (d_out + d_in)
    with d_out, d_in the distances to the shallower and the deeper
    neighbouring area. A connected part of band i that touches no deeper
    band (the deepest band, or the bottom of a side basin) is a pit: its
    depth grows towards d_i + step/2 at its point farthest from its edge,
    instead of sloping towards deeper water elsewhere in the lake. The pits of
    band full_pit_band, if given, grow by the whole step (the publisher states
    the depth the band ends at, as the Mecklenburg-Vorpommern areas do).
    """
    depth = np.full(bands.shape, np.nan, dtype="float32")
    steps = np.diff(levels) if len(levels) > 1 else np.array([1.0])
    for i, d in enumerate(levels):
        inside = bands == i
        if not inside.any():
            continue
        step = float(steps[min(i, len(steps) - 1)])
        d_out = distance_transform_edt(~(bands < i)) * res
        deeper = bands > i
        parts, n = label(inside, structure=np.ones((3, 3)))
        sloping = np.zeros(inside.shape, dtype=bool)
        if i + 1 < len(levels) and deeper.any():
            touching = np.unique(parts[binary_dilation(deeper, structure=np.ones((3, 3))) & inside])
            sloping = np.isin(parts, touching[touching > 0])
            if sloping.any():
                d_in = distance_transform_edt(~deeper)[sloping] * res
                o = d_out[sloping]
                depth[sloping] = d + (levels[i + 1] - d) * o / (o + d_in)
        pits = inside & ~sloping
        if pits.any():
            peak = np.asarray(maximum(d_out, labels=parts, index=np.arange(n + 1)))
            o = d_out[pits]
            share = 1.0 if i == full_pit_band else 0.5
            depth[pits] = d + share * step * o / np.maximum(peak[parts[pits]], res)
    return depth


def depth_grid(reader: shapefile.Reader, lake: dict):
    shapes, levels = [], set()
    xs, ys = [], []
    for i, rec in zip(lake["indices"], lake["records"]):
        geom = reader.shape(i)
        if not geom.points:
            continue
        depth = -float(rec["SPOT"])
        levels.add(depth)
        shapes.append((geom.__geo_interface__, depth))
        xs += [geom.bbox[0], geom.bbox[2]]
        ys += [geom.bbox[1], geom.bbox[3]]
    levels = sorted(levels)
    index = {d: i for i, d in enumerate(levels)}
    pad = 4 * GRID_M
    left = math.floor((min(xs) - pad) / GRID_M) * GRID_M
    top = math.ceil((max(ys) + pad) / GRID_M) * GRID_M
    w = int(math.ceil((max(xs) + pad - left) / GRID_M))
    h = int(math.ceil((top - (min(ys) - pad)) / GRID_M))
    # Whole multiples of GRID_ALIGN cells: the 25 m lake mask rounds the grid
    # down and the 10 m outline rounds it up, so any remainder would shorten
    # the one and stretch the other.
    w += -w % GRID_ALIGN
    h += -h % GRID_ALIGN
    transform = from_origin(left, top, GRID_M, GRID_M)
    bands = rasterize(
        [(g, index[d]) for g, d in sorted(shapes, key=lambda s: s[1])],
        out_shape=(h, w), transform=transform, fill=-1, dtype="int16",
    )
    return interpolate(bands, levels, GRID_M), transform, levels


# --- shore terrain and water level --------------------------------------------


def download(url: str, target: Path) -> None:
    """Download to a .part file and rename it when complete, so an
    interrupted run never leaves a truncated file under the final name."""
    # The process id keeps parallel shards (--shard) apart.
    partial = target.with_name(f"{target.name}.{os.getpid()}.part")
    for attempt in range(1, DOWNLOAD_ATTEMPTS + 1):
        try:
            urllib.request.urlretrieve(url, partial)
            break
        except urllib.error.HTTPError:
            raise  # a 404 is an answer, not a network hiccup
        except (urllib.error.URLError, urllib.error.ContentTooShortError, OSError) as error:
            partial.unlink(missing_ok=True)
            if attempt == DOWNLOAD_ATTEMPTS:
                raise
            print(f"{url}: {error}, retrying ({attempt}/{DOWNLOAD_ATTEMPTS})", file=sys.stderr)
            time.sleep(5 * attempt)
    publish_file(partial, target)


def publish_file(partial: Path, target: Path) -> None:
    """Rename partial to target; if another shard got there first, keep its
    file (Windows refuses to replace a file that is open elsewhere)."""
    try:
        partial.replace(target)
    except PermissionError:
        if not target.exists():
            raise
        partial.unlink()


def fetch_dgm(bounds, cache: Path) -> list[Path]:
    """DGM1 tiles (1 km, named by UTM km) around bounds, as deflate GeoTIFFs
    with CRS EPSG:25833. Tiles outside Brandenburg do not exist (404)."""
    left, bottom, right, top = bounds
    zips, tifs = cache / "zip", cache / "tif"
    zips.mkdir(parents=True, exist_ok=True)
    tifs.mkdir(parents=True, exist_ok=True)
    out = []
    for e in range(int((left - SHORE_PAD_M) // 1000), int((right + SHORE_PAD_M) // 1000) + 1):
        for n in range(int((bottom - SHORE_PAD_M) // 1000), int((top + SHORE_PAD_M) // 1000) + 1):
            tif = tifs / f"dgm_33{e}-{n}.tif"
            missing = zips / f"dgm_33{e}-{n}.missing"
            if tif.exists():
                out.append(tif)
                continue
            if missing.exists():
                continue
            z = zips / f"dgm_33{e}-{n}.zip"
            if not z.exists() and not tif.exists():
                try:
                    download(SURVEY["dgmTileUrl"].format(e=e, n=n), z)
                except urllib.error.HTTPError as ex:
                    if ex.code == 404:
                        missing.touch()
                        continue
                    raise
            if tif.exists():  # another shard converted it meanwhile
                out.append(tif)
                continue
            try:
                with zipfile.ZipFile(z) as zf:
                    name = next(n_ for n_ in zf.namelist() if n_.lower().endswith(".tif"))
                with rasterio.open(f"/vsizip/{z.as_posix()}/{name}") as src:
                    profile = src.profile
                    profile.update(crs=SRC_CRS, compress="deflate", predictor=3, tiled=True,
                                   blockxsize=256, blockysize=256, driver="GTiff")
                    data = src.read()
            except (FileNotFoundError, rasterio.errors.RasterioIOError):
                if not tif.exists():  # not a shard race: a real problem
                    raise
                out.append(tif)
                continue
            partial = tif.with_name(f"{tif.stem}.{os.getpid()}.part.tif")
            with rasterio.open(partial, "w", **profile) as dst:
                dst.write(data)
            publish_file(partial, tif)
            try:
                z.unlink(missing_ok=True)  # the compressed GeoTIFF replaces the zip
            except PermissionError:
                pass  # another shard still reads it; a later run removes it
            out.append(tif)
    return out


def dgm_samples(grid_zip: Path, tiles: list[Path]) -> np.ndarray:
    """DGM1 heights inside the lake mask."""
    lake = open_lake(grid_zip)
    try:
        mask = LakeMask(lake)
    finally:
        for ds in lake:
            ds.close()
    values = []
    h, w = mask.wet.shape
    for path in tiles:
        with rasterio.open(path) as ds:
            a = ds.read(1, masked=True)
            b = ds.bounds
            cols = ((b.left + (np.arange(ds.width) + 0.5) * ds.res[0] - mask.left) // MASK_M).astype(int)
            rows = ((mask.top - (b.top - (np.arange(ds.height) + 0.5) * ds.res[1])) // MASK_M).astype(int)
            col_ok, row_ok = (cols >= 0) & (cols < w), (rows >= 0) & (rows < h)
            if not col_ok.any() or not row_ok.any():
                continue
            sel = np.zeros(a.shape, dtype=bool)
            sel[np.ix_(row_ok, col_ok)] = mask.wet[np.ix_(rows[row_ok], cols[col_ok])]
            sel &= ~np.ma.getmaskarray(a)
            v = a.data[sel]
            values.append(v[np.isfinite(v)])
    return np.concatenate(values) if values else np.array([])


def dgm_level(grid_zip: Path, tiles: list[Path]) -> tuple[float, float]:
    """Most common 0.1 m bin of DGM1 inside the lake mask, and its share."""
    v = dgm_samples(grid_zip, tiles)
    if v.size == 0:
        return math.nan, 0.0
    edges = np.arange(math.floor(v.min()), math.ceil(v.max()) + LEVEL_BIN_M, LEVEL_BIN_M)
    if len(edges) < 2:
        return round(float(v.mean()), 2), 1.0
    hist = np.histogram(v, bins=edges)[0]
    i = int(hist.argmax())
    return round(float(edges[i] + LEVEL_BIN_M / 2), 2), round(float(hist[i]) / v.size, 3)


# --- one lake ------------------------------------------------------------------


def write_grid(path: Path, bed: np.ndarray, transform) -> None:
    with rasterio.open(
        path, "w", driver="GTiff", width=bed.shape[1], height=bed.shape[0], count=1,
        dtype="float32", crs=SRC_CRS, transform=transform, nodata=-9999.0,
        compress="deflate", predictor=3, tiled=True,
    ) as ds:
        ds.write(bed, 1)


def build_lake(lake_id: str, lake: dict, reader, cache: Path, out: Path, survey_sha: str) -> None:
    depth, transform, levels = depth_grid(reader, lake)
    rec = lake["records"][0]
    grids = cache / "grids"
    grids.mkdir(parents=True, exist_ok=True)
    tif, grid_zip = grids / f"{lake_id}.tif", grids / f"{lake_id}.zip"

    # Depth first at level 0 to find the water level, then as elevation.
    h, w = depth.shape
    bounds = (transform.c, transform.f - h * GRID_M, transform.c + w * GRID_M, transform.f)
    tiles = fetch_dgm(bounds, cache / "dgm")
    write_grid(tif, np.where(np.isnan(depth), -9999.0, -depth).astype("float32"), transform)
    with zipfile.ZipFile(grid_zip, "w", zipfile.ZIP_STORED) as zf:
        zf.write(tif, tif.name)
    level, share = dgm_level(grid_zip, tiles)
    dgm2 = next((float(d["DGM2"]) for d in lake["records"] if d.get("DGM2")), None)
    if dgm2 is None:
        if not share >= MIN_MODE_SHARE:
            print(f"{lake_id}: no DGM2 value and no clear DGM1 level ({level}, share {share}), skipped")
            grid_zip.unlink()
            tif.unlink()
            return
        method = "dgm1-over-lake-mask"
    elif share < MIN_MODE_SHARE:
        print(f"{lake_id}: DGM1 level {level} (share {share}) not clear, using DGM2 {dgm2}")
        level, method = dgm2, "survey-DGM2-at-lake-centre"
    else:
        # A clear DGM1 peak wins: the shore ring comes from DGM1 and must meet
        # the water line. Borker See: DGM1 38.85 m (share 0.9) against DGM2
        # 33.85 m, exactly 5 m off, most likely a typo in the survey table.
        method = "dgm1-over-lake-mask"
        if abs(level - dgm2) >= 1.0:
            print(f"{lake_id}: WARNING DGM1 level {level} differs from DGM2 {dgm2} by {level - dgm2:+.2f} m")
    write_grid(tif, np.where(np.isnan(depth), -9999.0, level - depth).astype("float32"), transform)
    with zipfile.ZipFile(grid_zip, "w", zipfile.ZIP_STORED) as zf:
        zf.write(tif, tif.name)
    tif.unlink()

    # build_water.py reads every *.tif of a folder: link this lake's tiles.
    shore = cache / "shore" / lake_id
    shore.mkdir(parents=True, exist_ok=True)
    for old in shore.glob("*.tif"):
        old.unlink()
    for t in tiles:
        os.link(t, shore / t.name)
    attribution = "; ".join(
        s["attribution"] for s in CONFIG["sources"] if s["id"] in (SURVEY["sourceId"], SURVEY["shoreSourceId"])
    )
    cmd = [
        sys.executable, str(HERE / "build_water.py"), str(grid_zip),
        "--name", lake_id, "--out", str(out), "--crs", SURVEY["crs"],
        "--max-zoom", str(MAX_ZOOM), "--attribution", attribution,
    ]
    if tiles:
        cmd += ["--shore", str(shore)]
    subprocess.run(cmd, check=True)

    info = {
        "id": lake_id,
        "name": lake["name"],
        "country": "DE",
        "sourceId": SURVEY["sourceId"],
        "shoreSourceId": SURVEY["shoreSourceId"] if tiles else None,
        "bbox": [round(v, 5) for v in transform_bounds(SRC_CRS, CRS.from_epsg(4326), *bounds)],
        "waterLevelM": level,
        "waterLevelMethod": method,
        "modeShare": share,
        "surveyDgm2LevelM": dgm2,
        "surveyWspM": rec.get("WSP") or None,
        "maxDepthBandM": levels[-1],
        "seeKz": lake["see_kz"],
        "surveyor": sorted({d["VERMESSER"] for d in lake["records"] if d.get("VERMESSER")}),
        "sourceDatetime": survey_datetime(lake["records"]),
        "bedSurvey": SURVEY["bedSurvey"],
        "method": "published",
        "href": SURVEY["url"],
        "sourceSha256": survey_sha,
        "gridZip": grid_zip.as_posix(),
        "crs": SURVEY["crs"],
    }
    if info["shoreSourceId"] is None:
        del info["shoreSourceId"]
    (out / f"{lake_id}-level.json").write_text(json.dumps(info, indent=2, ensure_ascii=False), "utf-8")
    print(f"{lake_id}: level {level} m ({method}), depth {levels[-1]} m, {len(tiles)} shore tiles", flush=True)


def fetch_survey(cache: Path) -> Path:
    z = cache / "seenvermessung.zip"
    if not z.exists():
        cache.mkdir(parents=True, exist_ok=True)
        print("seenvermessung.zip: downloading (250 MB)", flush=True)
        download(SURVEY["url"], z)
    x = cache / "x"
    done = x / ".extracted"  # written only after a complete extraction
    if not done.exists():
        with zipfile.ZipFile(z) as zf:
            zf.extractall(x)
        done.touch()
    return z


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("lakes", nargs="*", help="lake ids (de-<name>); default all")
    parser.add_argument("--release", required=True)
    parser.add_argument("--cache", type=Path, default=Path("cache/de/bb"))
    parser.add_argument("--min-depth", type=float, default=0.0, help="skip lakes shallower than this (m)")
    parser.add_argument("--list", action="store_true", help="list the lakes and exit")
    parser.add_argument(
        "--shard", default="0/1", help="i/n: build only every n-th lake starting at i, to run n processes in parallel"
    )
    args = parser.parse_args()

    survey_zip = fetch_survey(args.cache)
    shp = args.cache / "x" / "seenvermessung"
    lakes = read_survey(shp)
    if args.list:
        for lake_id, lake in sorted(lakes.items()):
            depth = lake_depth_m(lake)
            print(f"{lake_id}\t{lake['name']}\t{depth:g} m")
        return
    unknown = set(args.lakes) - set(lakes)
    if unknown:
        raise SystemExit(f"unknown lakes: {sorted(unknown)} (see --list)")

    out = Path("build") / args.release
    out.mkdir(parents=True, exist_ok=True)
    survey_sha = sha256_of(survey_zip)
    reader = shapefile.Reader(str(shp), encoding="utf-8")
    shard, shards = (int(v) for v in args.shard.split("/"))
    for index, (lake_id, lake) in enumerate(sorted(lakes.items())):
        if index % shards != shard:
            continue
        if args.lakes and lake_id not in args.lakes:
            continue
        if lake_depth_m(lake) < args.min_depth:
            continue
        if lake_area_m2(lake) < MIN_AREA_M2:
            # outlines.py drops areas under MIN_AREA_M2 and could not draw it.
            print(f"{lake_id}: {lake_area_m2(lake):.0f} m2, below {MIN_AREA_M2:.0f} m2, skipped")
            continue
        if (out / f"{lake_id}.pmtiles").exists() and (out / f"{lake_id}-level.json").exists():
            print(f"{lake_id}: built")
            continue
        build_lake(lake_id, lake, reader, args.cache, out, survey_sha)


if __name__ == "__main__":
    main()
