"""Build the Danube sections of viadonau's multibeam survey (waters_donau.json).

viadonau publishes the river bed as one zip of zips: per section an XYZ text
file on a regular 0.5 m grid (Gauss-Krueger M31 or M34, heights above the
Adriatic), plus the river's hectometre markers. A river has no single water
level: at mean water (Mittelwasser, KWD 2020) the surface drops up to 3 m
inside one reservoir and up to 18 m along a free-flowing stretch. The app assumes one flat level per water, so each point
is shifted by (reference level - mean water level at its river km). The water
surface is then flat at the reference level and every depth is right; the
heights are relative to mean water, not absolute, which the level file
records. The land tilts by at most 0.05 %, which is not visible.

The shore ring comes from the BEV ALS DTM (bev_shore.py, source in
waters_at.json), shifted the same way, so it meets the flattened water.

River km of a point: inverse-distance mean of the four nearest hectometre
markers (they stand on both banks every 100 m). Mean water at that km:
linear interpolation in KWD 2020 table 2; upstream of its first row
(Jochenstein reaches 9 km into the German stretch) the last 5 km are
extrapolated linearly.

    python pipeline/build_donau.py --release v0
    python pipeline/build_donau.py --release v0 at-donau-wachau
"""

from __future__ import annotations

import argparse
import io
import json
import re
import struct
import subprocess
import sys
import zipfile
from pathlib import Path

import numpy as np
import rasterio
from rasterio.crs import CRS
from rasterio.transform import Affine
from rasterio.warp import transform, transform_bounds
from rasterio.windows import Window
from scipy.spatial import cKDTree

from bev_shore import BEV_CRS, shore_folder
from fetch_swisstopo import sha256_of

HERE = Path(__file__).resolve().parent
CONFIG = HERE / "waters_donau.json"
CELL = 0.5
NODATA = -9999.0
STRIP_ROWS = 1024
# A grid whose points lie further than this from the nearest marker (median)
# is in the wrong reference system.
MAX_MARKER_DISTANCE_M = 400.0
# Danube markers count river km up to about 2232; tributary mouths use 5200+.
DANUBE_KM_MAX = 3000.0
SECTION_OVERLAP_KM = 0.5
# A power plant this close to a section's end bounds its mean water table.
DAM_WINDOW_KM = 1.5
# Deeper than this below mean water is a data error (see drop_implausible).
MAX_DEPTH_M = 40.0
OUTLIER_MARGIN_M = 10.0


def read_markers(shp_zip_bytes: bytes) -> tuple[np.ndarray, np.ndarray, list[str]]:
    """Hectometre markers: Web Mercator points, river km, area code."""
    z = zipfile.ZipFile(io.BytesIO(shp_zip_bytes))
    shp = z.read(next(n for n in z.namelist() if n.endswith(".shp")))
    dbf = z.read(next(n for n in z.namelist() if n.endswith(".dbf")))
    points, o = [], 100
    while o < len(shp):
        length = struct.unpack(">i", shp[o + 4 : o + 8])[0] * 2
        points.append(struct.unpack("<dd", shp[o + 12 : o + 28]))
        o += 8 + length
    count, header_len, record_len = struct.unpack("<xxxxIHH", dbf[:12])
    fields, o = [], 32
    while dbf[o] != 0x0D:
        fields.append((dbf[o : o + 11].split(b"\0")[0].decode(), dbf[o + 16]))
        o += 32
    km, area = [], []
    for i in range(count):
        rec = dbf[header_len + i * record_len + 1 : header_len + (i + 1) * record_len]
        values, p = {}, 0
        for name, length in fields:
            values[name] = rec[p : p + length].decode("utf-8", "replace").strip()
            p += length
        km.append(float(re.match(r"[\d.]+", values["HEKTOMETER"]).group(0)))
        area.append(values["BEREICH"])
    return np.array(points), np.array(km), area


def read_mean_water(csv_path: Path):
    """KWD 2020 table 2, Danube rows: (river km, mean water, label), km
    ascending. Each power plant has two rows a few hundred metres apart,
    "KW <name> OW" (head water) and "KW <name> UW" (tail water), with a step
    of 9 to 15 m between them."""
    rows = []
    for line in csv_path.read_bytes().decode("cp1252").splitlines():
        m = re.match(r"^([^;]*);(\d+\.\d+);([\d.]+);([\d.]+);", line)
        if m and float(m.group(2)) > 1800:  # the Donaukanal rows use canal km
            rows.append((float(m.group(2)), float(m.group(4)), m.group(1).strip()))
    rows.sort()
    return rows


def section_mean_water(rows, lo: float, hi: float):
    """Mean water by river km for the section lo..hi.

    Interpolating across a power plant would put the points just below a dam
    on a ramp between its head and tail water, metres off. So a section uses
    only the rows between the head water of the plant at its lower end and the
    tail water of the plant at its upper end (a plant within DAM_WINDOW_KM of
    the section's end), and points beyond them get the level at that row.
    Without a plant at the upper end (Jochenstein reaches 9 km past the
    table's first row) the last 5 km are extrapolated linearly.
    """
    km = np.array([r[0] for r in rows])
    mw = np.array([r[1] for r in rows])
    label = [r[2] for r in rows]
    tail = [k for k, l in zip(km, label) if l.startswith("KW") and l.endswith("UW") and abs(k - hi) <= DAM_WINDOW_KM]
    head = [k for k, l in zip(km, label) if l.startswith("KW") and l.endswith("OW") and abs(k - lo) <= DAM_WINDOW_KM]
    top = min(tail) if tail else None
    bottom = max(head) if head else None
    keep = np.ones(len(km), dtype=bool)
    if top is not None:
        keep &= km <= top
    if bottom is not None:
        keep &= km >= bottom
    km, mw = km[keep], mw[keep]
    end = km >= km[-1] - 5
    slope = np.polyfit(km[end], mw[end], 1)[0]

    def mean_water(x: np.ndarray) -> np.ndarray:
        out = np.interp(x, km, mw)  # constant beyond both ends
        if top is None:
            above = x > km[-1]
            out[above] = mw[-1] + (x[above] - km[-1]) * slope
        return out

    return mean_water, (float(km[0]), float(km[-1])), (bottom, top)


def read_canal_water(csv_path: Path, discharge: float):
    """KWD 2020 table 2, Donaukanal rows: water level at `discharge`, linear
    between the table's discharge columns (80, 120, 160, 200 m3/s), by canal km."""
    lines = csv_path.read_bytes().decode("cp1252").splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith("Donaukanal;"))
    flows = [float(v.split()[0]) for v in lines[start + 1].split(";")[2:] if v.strip()]
    if not flows[0] <= discharge <= flows[-1]:
        raise SystemExit(f"discharge {discharge} outside the table's {flows}")
    j = max(i for i, f in enumerate(flows) if f <= discharge and i < len(flows) - 1)
    frac = (discharge - flows[j]) / (flows[j + 1] - flows[j])
    rows = []
    for line in lines[start + 3 :]:
        if not line.strip(" ;"):
            break  # end of the Donaukanal block
        m = re.match(r"^[^;]*;(\d+\.\d+);" + ";".join([r"([\d.]+)"] * len(flows)), line)
        if m:
            levels = [float(m.group(k + 2)) for k in range(len(flows))]
            rows.append((float(m.group(1)), levels[j] + frac * (levels[j + 1] - levels[j])))
    rows.sort()
    km = np.array([r[0] for r in rows])
    level = np.array([r[1] for r in rows])
    return (lambda x: np.interp(x, km, level)), (float(km[0]), float(km[-1]))


def parse_xyz_block(block: bytes) -> np.ndarray:
    """Lines of "x,y,z" -> (n, 3). np.fromstring stops silently at the first
    token it cannot parse, so the count is checked against the lines."""
    text = block.replace(b"\r", b"").strip(b"\n")
    lines = text.count(b"\n") + 1
    try:
        values = np.fromstring(text.replace(b"\n", b","), sep=",")
    except ValueError as error:  # newer numpy raises instead of stopping
        raise SystemExit(f"XYZ block of {lines} lines is malformed: {error}") from error
    if values.size != 3 * lines:
        raise SystemExit(f"XYZ block of {lines} lines parsed to {values.size} values, expected {3 * lines}")
    return values.reshape(-1, 3)


def read_xyz(stream) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    xs, ys, zs = [], [], []
    rest = b""
    while True:
        block = stream.read(64 << 20)
        if not block:
            break
        block = rest + block
        cut = block.rfind(b"\n")
        if cut < 0:  # no complete line yet: keep it for the next read or EOF
            rest = block
            continue
        rest, block = block[cut + 1 :], block[:cut]
        a = parse_xyz_block(block)
        xs.append(a[:, 0])
        ys.append(a[:, 1])
        zs.append(a[:, 2].astype(np.float32))
    if rest.strip():
        a = parse_xyz_block(rest)
        xs.append(a[:, 0])
        ys.append(a[:, 1])
        zs.append(a[:, 2].astype(np.float32))
    return np.concatenate(xs), np.concatenate(ys), np.concatenate(zs)


def river_km(x, y, crs: str, markers_wm: np.ndarray, markers_km: np.ndarray) -> tuple[np.ndarray, float]:
    """River km of every point, and the median distance to the nearest marker."""
    mx, my = transform("EPSG:3857", crs, markers_wm[:, 0].tolist(), markers_wm[:, 1].tolist())
    tree = cKDTree(np.c_[mx, my])
    km = np.empty(len(x), dtype=np.float64)
    nearest = np.empty(len(x), dtype=np.float32)
    step = 5_000_000
    for s in range(0, len(x), step):
        d, i = tree.query(np.c_[x[s : s + step], y[s : s + step]], k=4, workers=-1)
        w = 1.0 / np.maximum(d, 1.0) ** 2
        km[s : s + step] = (markers_km[i] * w).sum(axis=1) / w.sum(axis=1)
        nearest[s : s + step] = d[:, 0]
    return km, float(np.median(nearest))


def drop_implausible(name: str, x, y, z, level: float):
    """Safety net: remove patches of impossible heights, with a margin.

    The Austrian Danube is at most about 30 m deep, so a point more than
    MAX_DEPTH_M below mean water is an error (in the data, or in its river km);
    every point within OUTLIER_MARGIN_M of one is dropped as well, so no fringe
    of the patch survives. A clean build drops nothing; anything it does drop
    is printed and worth a look.
    """
    bad = z < level - MAX_DEPTH_M
    if not bad.any():
        return x, y, z
    cell = OUTLIER_MARGIN_M
    keys = lambda cx, cy: cx.astype(np.int64) * 1_000_003 + cy.astype(np.int64)
    bx, by = np.floor(x[bad] / cell), np.floor(y[bad] / cell)
    near = np.unique(np.concatenate(
        [keys(bx + dx, by + dy) for dx in (-1, 0, 1) for dy in (-1, 0, 1)]
    ))
    drop = np.isin(keys(np.floor(x / cell), np.floor(y / cell)), near)
    print(
        f"{name}: dropped {drop.sum():,} points ({bad.sum():,} deeper than {MAX_DEPTH_M:.0f} m "
        f"below mean water, plus a {cell:.0f} m margin)",
        flush=True,
    )
    keep = ~drop
    return x[keep], y[keep], z[keep]


def write_grid(path: Path, x, y, z, crs: str) -> tuple[float, float, float, float]:
    """Points on the 0.5 m lattice -> tiled float32 GeoTIFF inside a stored zip."""
    left, top = x.min() - CELL / 2, y.max() + CELL / 2
    col = np.rint((x - left - CELL / 2) / CELL).astype(np.int64)
    row = np.rint((top - CELL / 2 - y) / CELL).astype(np.int64)
    width, height = int(col.max()) + 1, int(row.max()) + 1
    order = np.argsort(row, kind="stable")
    row, col, z = row[order], col[order], z[order]
    tif = path.with_suffix(".tif")
    profile = dict(
        driver="GTiff", width=width, height=height, count=1, dtype="float32",
        crs=CRS.from_string(crs), transform=Affine(CELL, 0, left, 0, -CELL, top),
        nodata=NODATA, tiled=True, blockxsize=512, blockysize=512,
        compress="deflate", predictor=3, BIGTIFF="YES",
    )
    with rasterio.open(tif, "w", **profile) as dst:
        bounds = np.searchsorted(row, np.arange(0, height + STRIP_ROWS, STRIP_ROWS))
        for k, r0 in enumerate(range(0, height, STRIP_ROWS)):
            rows = min(STRIP_ROWS, height - r0)
            strip = np.full((rows, width), NODATA, dtype=np.float32)
            a, b = bounds[k], bounds[k + 1]
            strip[row[a:b] - r0, col[a:b]] = z[a:b]
            dst.write(strip, 1, window=Window(0, r0, width, rows))
    # build_water.py reads its sources from a zip; store, do not compress again.
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_STORED, allowZip64=True) as zf:
        zf.write(tif, tif.name)
    tif.unlink()
    return left, top - height * CELL, left + width * CELL, top


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("waters", nargs="*", help="ids from waters_donau.json; default all")
    parser.add_argument("--release", required=True)
    parser.add_argument("--cache", type=Path, default=Path("cache/at/donau"))
    args = parser.parse_args()

    config = json.loads(CONFIG.read_text("utf-8"))
    source = config["sources"][0]
    shore_source = next(s for s in json.loads((HERE / "waters_at.json").read_text("utf-8"))["sources"]
                        if s["id"] == "bev-als-dtm")
    outer_path = args.cache / "OpenData_SGA.zip"
    if not outer_path.exists():
        raise SystemExit(f"{outer_path} missing; download {config['download']}")
    # The KWD table is small and lives in the repository, pinned by checksum,
    # so a build stays reproducible if viadonau moves or replaces the file.
    table_path = HERE / config["meanWaterTableFile"]
    if sha256_of(table_path) != config["meanWaterTableSha256"]:
        raise SystemExit(f"{table_path} does not match meanWaterTableSha256 in {CONFIG.name}")
    outer = zipfile.ZipFile(outer_path)
    members = [n for n in outer.namelist() if n.endswith(".zip")]
    all_wm, all_km, areas = read_markers(outer.read(next(n for n in members if "Hektometer" in n)))
    areas = np.array(areas)
    danube_rows = read_mean_water(table_path)
    outer_sha = sha256_of(outer_path)
    # Per release, so a newer build never overwrites the grids an older
    # release's level files (and outlines.py) refer to.
    grids = args.cache / "grid" / args.release
    grids.mkdir(parents=True, exist_ok=True)
    out = Path("build") / args.release
    out.mkdir(parents=True, exist_ok=True)

    for water in config["waters"]:
        if args.waters and water["id"] not in args.waters:
            continue
        name, crs = water["id"], water["crs"]
        canal = water.get("canal")
        # The marker file also holds the tributaries' mouths in their own km
        # (Traun 5200, Enns 5400, Ybbs 5600, Donaukanal 6100): a point there
        # must take its km from the Danube markers, or it gets the
        # extrapolated mean water of km 5200 (hundreds of metres off).
        if canal:
            # The Donaukanal: its own markers (canal km + 6100) and its own
            # table, which gives levels per discharge instead of mean water.
            pick = (all_km >= 6100) & (all_km < 6200)
            markers_wm, markers_km = all_wm[pick], all_km[pick] + canal["markerKmOffset"]
            mean_water, table_range = read_canal_water(table_path, canal["dischargeM3s"])
            dams = (None, None)
        else:
            pick = all_km < DANUBE_KM_MAX
            markers_wm, markers_km = all_wm[pick], all_km[pick]
            mean_water, table_range, dams = section_mean_water(
                danube_rows, min(water["kmUp"], water["kmDown"]), max(water["kmUp"], water["kmDown"])
            )
        # Section zips are named after their upstream km, e.g. KM_2038k0_...
        up = water.get("zipPrefix") or f"KM_{int(water['kmUp'])}k{round(water['kmUp'] * 10) % 10}_"
        member = next((n for n in members if n.rsplit("/", 1)[-1].lower().startswith(up.lower())), None)
        if member is None:
            raise SystemExit(f"{name}: no section zip named {up}... in {outer_path}; set zipPrefix")
        inner = zipfile.ZipFile(io.BytesIO(outer.read(member)))
        txt = next(n for n in inner.namelist() if n.lower().endswith(".txt"))
        if not txt.startswith(water["code"] + "_AB_"):
            raise SystemExit(f"{name}: {member} holds {txt}, expected code {water['code']}")
        survey = re.search(r"_AB_MB_(\d{4})(\d{2})_", txt)
        if not survey:
            raise SystemExit(f"{name}: no survey month (_AB_MB_YYYYMM_) in {txt}")
        print(f"{name}: reading {txt}", flush=True)
        with inner.open(txt) as stream:
            x, y, z = read_xyz(stream)
        km, distance = river_km(x, y, crs, markers_wm, markers_km)
        if distance > MAX_MARKER_DISTANCE_M:
            raise SystemExit(f"{name}: points lie {distance:.0f} m from the markers; wrong CRS {crs}?")
        # Some files reach into the neighbouring section (Altenwoerth's runs on
        # to km 2010); keep each to its own km range plus a small overlap.
        lo, hi = sorted((water["kmUp"], water["kmDown"]))
        inside = (km >= lo - SECTION_OVERLAP_KM) & (km <= hi + SECTION_OVERLAP_KM)
        if not inside.all():
            print(f"{name}: {(~inside).sum():,} points outside km {lo}..{hi} dropped", flush=True)
            x, y, z, km = x[inside], y[inside], z[inside], km[inside]
        del inside
        mid = (water["kmUp"] + water["kmDown"]) / 2
        level = round(float(mean_water(np.array([mid]))[0]), 2)
        shift = (level - mean_water(km)).astype(np.float32)
        print(
            f"{name}: {len(z):,} points, km {km.min():.1f}..{km.max():.1f}, markers {distance:.0f} m, "
            f"reference level {level} m, shift {shift.min():+.2f}..{shift.max():+.2f} m",
            flush=True,
        )
        z = z + shift
        del km, shift
        x, y, z = drop_implausible(name, x, y, z, level)
        grid_zip = grids / f"{name}.zip"
        bounds = write_grid(grid_zip, x, y, z, crs)
        del x, y, z

        def shift_at(ex, ey, crs=crs, level=level, mean_water=mean_water, markers=(markers_wm, markers_km)):
            # The shore's heights get the same shift as the river bed's.
            sx, sy = transform(BEV_CRS, crs, list(ex), list(ey))
            k, _ = river_km(np.asarray(sx), np.asarray(sy), crs, *markers)
            return level - mean_water(k)

        shore = shore_folder(name, grid_zip, crs, args.cache.parent, shift=shift_at,
                             variant=f"level {level}, table {config['meanWaterTableSha256'][:12]}, "
                                     f"archive {outer_sha[:12]}")
        subprocess.run(
            [
                sys.executable, str(HERE / "build_water.py"), str(grid_zip),
                "--name", name, "--out", str(out), "--crs", crs, "--shore", str(shore),
                "--attribution", f"{source['attribution']}; {shore_source['attribution']}",
            ],
            check=True,
        )
        info = {
            "id": name,
            "name": water["name"],
            "country": "AT",
            "sourceId": source["id"],
            "shoreSourceId": shore_source["id"],
            "crs": crs,
            "verticalDatum": config["verticalDatum"],
            "waterLevelM": level,
            "waterLevelNote": (
                (f"KWD 2020 water level at {canal['dischargeM3s']} m3/s ({canal['dischargeNote']}) at canal km {mid:.1f}"
                 if canal else f"mean water (KWD 2020) at river km {mid:.1f}")
                + "; heights are shifted per km so that this level is flat across the section "
                "(relative to mean water, not absolute)"
            ),
            "elevationReference": "mean-water-flattened",
            "riverKm": [water["kmDown"], water["kmUp"]],
            "powerPlantKm": {"headWaterBelow": dams[0], "tailWaterAbove": dams[1]},
            "meanWaterTableKm": list(table_range),
            "sourceDatetime": f"{survey.group(1)}-{survey.group(2)}-01T00:00:00Z",
            "method": "published",
            "href": config["download"],
            "sourceSha256": outer_sha,
            "gridZip": grid_zip.as_posix(),
            "bbox": [round(v, 5) for v in transform_bounds(CRS.from_string(crs), CRS.from_epsg(4326), *bounds)],
        }
        if "countries" in water:
            info["countries"] = water["countries"]
        (out / f"{name}-level.json").write_text(json.dumps(info, indent=2, ensure_ascii=False), "utf-8")
        print(f"{name}: done", flush=True)


if __name__ == "__main__":
    main()
