# How the pack is built

This is the runbook for producing the bathymetry pack: where the source data
comes from, how it is downloaded and converted, and how the result is
published. It is written so that someone new to the repository (or the
Submersion maintainers, should they take it over) can reproduce every step.

> Status: prototype. Steps marked **(planned)** are not automated yet; they
> describe the intended process and are done by hand until then.

## Overview

```
original server ──fetch──> cache/ ──convert──> build/*.pmtiles ──publish──> GitHub release
  (swisstopo, ...)        raw zips             one archive per lake          + manifest.json
```

| Stage | Tool | Output | In git? |
|---|---|---|---|
| Fetch lake bed | `pipeline/fetch_swisstopo.py` | `cache/<source file>.zip` | no (ignored) |
| Fetch shore | `pipeline/fetch_swissalti3d.py` | `cache/swissalti3d/<lake>/*.tif` | no (ignored) |
| Convert | `pipeline/build_water.py` | `build/<release>/ch-<lake>.pmtiles`, `-report.json` | no (ignored) |
| All lakes in one go | `pipeline/build_all.py` | the three stages above for every lake | no (ignored) |
| Lake outlines | `pipeline/outlines.py` | `build/<release>/outlines.geojson` | no (ignored) |
| Water level, manifest | `pipeline/water_level.py`, `pipeline/make_manifest.py` | `build/<release>/upload/` | no (ignored) |
| Publish | `pipeline/publish.py` (uses `gh`) | release assets | no, release only |

Short version, everything for Switzerland:

```sh
.venv/Scripts/python pipeline/build_all.py --release v0          # hours; resumes if interrupted
.venv/Scripts/python pipeline/outlines.py --release v0           # minutes
.venv/Scripts/python pipeline/make_manifest.py --release v0 \
    --base-url https://github.com/<owner>/submersion-bathymetry-pack/releases/download/v0
.venv/Scripts/python pipeline/publish.py --release v0 --repo <owner>/submersion-bathymetry-pack
```

The scripts import each other, so run them as `python pipeline/<script>.py`
from the repository root (not with `python -I`).

Only code and documentation are committed. Raw and generated data never go
into git; `.gitignore` excludes `cache/`, `build/`, `*.zip` and `*.pmtiles`.

## 1. Set up

Requirements: Python 3.12 and, for publishing, the GitHub CLI (`gh`).

```sh
python -m venv .venv
.venv/Scripts/python -m pip install -r requirements.txt   # Windows
.venv/bin/python -m pip install -r requirements.txt       # Linux, macOS
```

`rasterio` ships its own GDAL, so no separate GDAL installation is needed.

## 2. Fetch the source data

### Switzerland: swisstopo swissBATHY3D

- Publisher: Federal Office of Topography swisstopo.
- Catalogue: STAC collection `ch.swisstopo.swissbathy3d` at
  `https://data.geo.admin.ch/api/stac/v1`. One item per lake
  (`swissbathy3d_<lake>`).
- Asset used: `*.esriasciigrid.zip` (ESRI ASCII grids). The same item also
  offers an XYZ variant, which is not used.
- Content: lake-bed elevation, 1 m cells, coordinates LV95 (EPSG:2056), heights
  LN02, values in metres above sea level (not depths). A lake is split into
  1 km grid files inside the zip; cells without data are `-9999`.
- Size: from a few MB to about 240 MB per lake (Walensee 88 MB).

```sh
.venv/Scripts/python pipeline/fetch_swisstopo.py --list       # lakes, survey year, last update
.venv/Scripts/python pipeline/fetch_swisstopo.py walensee     # download into cache/
```

The script verifies every download against the SHA-256 that the swisstopo
server sends in the `X-Amz-Meta-Sha256` header, and skips a file that is
already present with the right checksum. The same header lets the update check
detect a new revision without downloading the file.

### Switzerland: swisstopo swissALTI3D (shore terrain)

- Catalogue: STAC collection `ch.swisstopo.swissalti3d`, one item per 1 km tile
  and survey year (`swissalti3d_<year>_<x km>-<y km>`).
- Asset used: cloud-optimized GeoTIFF, `*_2_2056_5728.tif` (2 m). A 0.5 m
  variant exists; for a whole ring it is 1.1 to 1.6 GB per lake, so 2 m is
  used for now and 0.5 m is kept for a later, narrower shore zone.
- Heights LN02, same as swissBATHY3D, so the two surfaces meet without a
  datum shift. Over lakes the model shows the water surface.

```sh
.venv/Scripts/python pipeline/fetch_swissalti3d.py \
    cache/swissbathy3d_walensee_2056_5728.esriasciigrid.zip \
    --resolution 2 --margin 1000 --cache cache/swissalti3d/walensee   # 82 tiles, 86 MB
.venv/Scripts/python pipeline/fetch_swissalti3d.py <lake zip> --dry-run   # size only
```

Only a ring along the shore is downloaded: every 1 km tile within `--margin`
metres of the lake, found from a coarse (25 m) read of the lake-bed grid.
Tiles that the lake bed covers completely are skipped, and so are dry tiles
farther away. For a large lake this is a fraction of its bounding box. For
each tile only the newest survey year is downloaded, checked against the
server's SHA-256. Keep one folder per lake: `build_water.py --shore` uses
every GeoTIFF in the folder it is given.

Tiles exist only for Switzerland, so lakes on the border (Bodensee, Lac Léman,
Lago Maggiore) get shore terrain on the Swiss side only.

### Water level

Depth is shown relative to a fixed water level per lake (see
[format.md](format.md)). swissBATHY3D stops short of the water line, so its
highest cell is too low (Walensee: 417.2 m against 419 m). swissALTI3D, on the
other hand, models lake surfaces as flat areas at the water level of its
survey. `water_level.py` samples the shore tiles only where the lake bed has
data and takes the most common 0.1 m elevation there:

```sh
.venv/Scripts/python pipeline/water_level.py <lake zip> --shore cache/swissalti3d/<lake>
# {"waterLevelM": 418.7, "bedTopM": 417.22, "modeShare": 0.998}
```

`modeShare` is the part of the samples in that 0.1 m bin; a value well below
0.5 means the peak is not clear and the level must be checked by hand.
Without the restriction to the lake, flat land outnumbers the water around a
small lake (Rotsee gave 433.6 m instead of 419.4 m).

The search runs from the deepest lake-bed cell to 20 m above the highest one.
A window anchored at the highest cell is not enough: some grids carry cells
above the water (islands such as the St. Petersinsel in Bielersee, shore
patches), so the highest cell can lie tens of metres above the level. The first
v0 run used such a window and gave Bielersee 483.6 m instead of 429.2 m, and
Thunersee 684.6 m instead of 557.7 m. `make_manifest.py` recomputes every level
whose level file does not carry the current method marker.

### Austria

Austrian publishers each use their own portal, reference system and height
datum, so every Austrian water is described in `pipeline/waters_at.json`
(download URL, source CRS, the publisher's reference water level, and its
source entry for the manifest) and built with `build_at.py`:

```sh
.venv/Scripts/python pipeline/build_at.py --release v0      # all waters in waters_at.json
```

It downloads into `cache/at/`, builds `build/<release>/<id>.pmtiles` with
`build_water.py --crs <EPSG> --attribution <text>`, and writes a level file
with `"method": "published"` that `make_manifest.py` turns into a manifest
entry as it is. No shore terrain is added for Austria yet. The Austria-wide
terrain model on data.gv.at ("Digitales Geländemodell (DGM) Österreich",
dataset d88a1246-9684-480b-a480-ff63286b35b7) has 10 m cells and comes as one
deflate-compressed 1.96 GB GeoTIFF in a zip, which cannot be read in parts;
state 1 m models (Steiermark, Salzburg, Vorarlberg) exist, but none was found
for Kärnten yet.

The source CRS is always given as an EPSG code instead of being read from the
file: the Wörthersee GeoTIFF describes MGI / Austria GK M31 without the datum
shift to WGS84, and read as it is, it lands up to about 100 m off.

| Water | Publisher | Status |
|---|---|---|
| Wörthersee (1 m) | Land Kärnten, via data.gv.at, CC BY | Built. GeoTIFF in a 52 MB zip, EPSG:31258, heights above the Adriatic (Gebrauchshöhen), survey October 2017. Reference level 440.2 m stated by the publisher. A 0.25 m COG (920 MB) exists as well. |
| Achensee (0.5 m) | TIWAG, via data.gv.at | Listed under CC BY 4.0, but none of its files has a download URL (checked again 13.12.2026); requested from the publisher. |
| Bodensee | Land Vorarlberg (VoGIS) | Only hillshade (WMS/WCS) and contour lines (CC BY 4.0) are downloadable, no elevation grid. Not needed: swissBATHY3D covers the whole lake. |
| Salzburg lakes | Land Salzburg | Contour lines only (Fuschlsee, Trumer Seen, Wallersee, Wolfgangsee, Zeller See); not used. |
| Danube (0.5 m) | viadonau, via data.gv.at, CC BY 4.0 | Built with `build_donau.py`, see below. |
| Traunsee, Mondsee (0.5 m) | Land Oberösterreich (DORIS) | Multibeam 2022 and 2021, viewable as ArcGIS elevation tiles, no licence stated; requested from the publisher (19.12.2026). |
| Lakes surveyed by universities | Uni Innsbruck, BOKU Wien | Multibeam data of Millstätter See, Fernpass lakes, Hechtsee, Heiterwanger See, Hallstätter See, Altausseer See, Grundlsee exists but is not published; requested (19.12.2026). |

Laser scans (BEV ALS DTM 1 m, tiris DGM 50 cm) do not help for lake beds:
checked on 31 Austrian lakes on 19.12.2026, they show a flat water surface
everywhere except in reservoirs and bathing lakes that were drained during
the flight.

### Danube

viadonau's "Sohlgrundaufnahmen der Donau" come as one zip (1.7 GB) of
section zips, each an XYZ text file on a regular 0.5 m grid with heights
above the Adriatic, plus the river's hectometre markers (Web Mercator). The
reference system is not stated; checked against the markers it is
EPSG:31255 (M31) from Jochenstein to Ybbs and EPSG:31256 (M34) from Melk to
the Slovak border. `waters_donau.json` lists the 13 Danube sections and
the Donaukanal with their river km and CRS; `build_donau.py` verifies the CRS against the markers and
stops when the points lie far from them.

A river has no single water level. At mean water (KWD 2020, table 2, one
value per river km) the surface drops by 0.4 to 3 m inside one reservoir
and by up to 18 m along a free-flowing stretch (Wachau 9 m, east of Vienna
18 m), and the app draws one flat water level per water. `build_donau.py` therefore
shifts every point by (reference level - mean water at its river km), the
river km being the inverse-distance mean of the four nearest markers. The
reference level is the mean water at the middle of the section. Each power
plant has two table rows a few hundred metres apart, head and tail water,
with a step of 9 to 15 m; interpolating across it put points just below a
dam on a ramp, metres off. A section therefore uses only the rows between
the head water of the plant at its lower end and the tail water of the plant
at its upper end, and points beyond them take the level of that row. The marker
file also holds the mouths of tributaries in their own km (Traun 5200, Enns
5400, Ybbs 5600, Donaukanal 6100); only markers below km 3000 count for the
Danube, otherwise a point in a mouth gets the mean water of "km 5200" and
lands hundreds of metres off. Some section files reach into their neighbour
(Altenwörth runs on to km 2010), so each is cut to its km range plus 0.5 km.
As a safety net, points more than 40 m below mean water (the Austrian Danube
is at most about 30 m deep) are dropped with a 10 m margin and reported; a
clean build drops none. Depths are
then right everywhere, but heights are relative to mean water, not absolute:
the level file and the manifest entry carry `"elevationReference":
"mean-water-flattened"`. Upstream of the table's first row (Jochenstein
reaches 9 km into the German stretch) mean water is extrapolated from the
last 5 km.

```sh
# download https://cloud.viadonau.org/index.php/s/YzZ2SaLgBtajjyh/download
#   -> cache/at/donau/OpenData_SGA.zip
# (the KWD table is already in pipeline/data/)
.venv/Scripts/python pipeline/build_donau.py --release v0      # all sections
```

The KWD 2020 table 2 is kept in the repository,
`pipeline/data/viadonau_KWD_2020_Tafel2.csv`, byte for byte as viadonau
publishes it (`meanWaterTable` in `waters_donau.json`, CC BY 4.0,
"viadonau" as author). It is small, and a copy keeps builds reproducible if
the file moves or a newer edition replaces it; `build_donau.py` checks it
against `meanWaterTableSha256` and stops on a mismatch. `.gitattributes`
keeps git from converting it. The format:

- Encoding cp1252, CRLF line ends, fields separated by `;`.
- Eleven lines of title, author and notes, then the Danube block with the
  header `Donau;Strom-km;RNW;MW;HSW` and a units line (`[m ü.A.]`, metres
  above the Adriatic).
- One row per river km (2223.05 at Achleiten down to the Slovak border) plus
  named rows for places, gauges and mouths. A power plant has two named
  rows, `KW <name> OW` (head water) and `KW <name> UW` (tail water). The
  first field holds the name and is empty on plain km rows. RNW is low
  navigable water, MW mean water and HSW highest navigable water level; the
  build uses MW.
- After blank lines the Donaukanal block, `Donaukanal;Wasserspiegel bei
  einem Durchfluss von`, with columns `Kanal-km` and the water level at 80,
  120, 160 and 200 m³/s, from Nußdorf (km 0.58) to the mouth (km 17.04).
- The table says values between rows may be interpolated linearly.

To move to a newer edition, replace the file, update `meanWaterTable`,
`meanWaterTableFile` and `meanWaterTableSha256`, check that the format above
still holds, and rebuild the Danube under a new revision.

The Donaukanal is built the same way with two differences. Its markers count
canal km plus 6100, and its KWD table gives water levels for four discharges
(80, 120, 160, 200 m³/s) instead of mean water. The level is interpolated at
132.2 m³/s, the mean of the daily discharges 1997-2020 at gauge Wien
(Brigittenau), HZB 207209 (eHYD bulk download
`https://ehyd.gv.at/services/AreaSelection/download?cat=owf&reg=10`,
`Q-Tagesmittel-207209.csv`). Near the mouth the Danube's backwater governs
the level: there the table lies up to 0.9 m below Danube mean water.

Heights in the Austrian sources refer to the Adriatic, the Swiss ones to
LN02. This does not matter for depths, because each water's level is given in
the same datum as its data, but absolute elevations of Austrian and Swiss
waters are not directly comparable to the decimetre.

Before adding a source, record in this document: where the files come from,
the licence and required attribution, the coordinate reference system, the
vertical reference, the cell size, and how a new revision can be detected.

## 3. Convert

Production build (one archive per water body, constant memory):

```sh
.venv/Scripts/python pipeline/build_water.py \
    cache/swissbathy3d_walensee_2056_5728.esriasciigrid.zip \
    --name ch-walensee --shore cache/swissalti3d/walensee --out build/v0
```

`build_water.py` processes the finest level in blocks of 16 x 16 tiles and
reads only the source grids that overlap each block, so Bodensee needs no more
memory than Walensee. It writes Terrarium WebP (method 4), 256 px tiles, z10
to z17, plus `build/<name>-report.json`. The read window of every block is
snapped to the source pixel grid; without that, GDAL shifts the source by a
fraction of a pixel. Compared with the in-memory prototype, 99.3 % of the
pixels agree within 5 cm; the rest sit on the edge of the surveyed area.

Elevations are rounded to 1/16 m (`--quant`), which halves the archive size
against Terrarium's native 4 mm steps.

Which blocks are built: every block with lake bed (decided from a 25 m mask
of the lake grid, before any full-resolution read) and, when shore data is
given, its eight neighbours, so the shore ring is not cut off where the
shoreline is close to a block edge. A block with neither lake bed nor shore
data is skipped.

### All lakes

`build_all.py` runs fetch, shore fetch, water level and build for every lake
swisstopo lists (or the lakes named on the command line), smallest archive
first, into `build/<release>/`. A lake whose archive and level file already
exist is skipped, so a stopped run continues where it left off. It stops
before the next lake when `cache/` holds more than `--cache-limit-gb`
(default 9 GB).

The in-memory prototype below is kept for format experiments.

### Prototype (format experiments)

```sh
.venv/Scripts/python pipeline/prototype.py \
    cache/swissbathy3d_walensee_2056_5728.esriasciigrid.zip --name walensee
```

What happens, in order:

1. **Mosaic.** All grid files in the zip are merged into one raster (GDAL
   reads them straight from the zip).
2. **Reproject** to Web Mercator (EPSG:3857) at the finest zoom level, with
   bilinear resampling. The pixel grid is aligned to the XYZ tile grid, so
   every tile is cut without further resampling. Default finest level: z17
   with 256 px tiles, about 0.8 m per pixel at 47 degrees north, so 1 m source
   data keeps its detail.
3. **Pyramid.** Each coarser level is the NaN-aware mean of 2x2 pixels of the
   level below, down to z10. Pixels without data stay empty; a pixel with some
   data averages only the valid part.
4. **Encode** each tile that contains data. Elevations stay in metres above
   sea level. The prototype writes three encodings so they can be compared:
   Terrarium WebP lossless, Terrarium PNG, and UInt16 with offset and scale
   plus Deflate. No-data is Terrarium RGB `(0, 0, 0)` (-32768 m) or `0xFFFF`.
5. **Write** one PMTiles v3 archive per variant to `build/`, plus
   `build/<lake>-report.json` with tile counts and bytes per zoom level.

Options:

| Option | Default | Meaning |
|---|---|---|
| `--sizes` | `256,512` | tile sizes to write |
| `--encodings` | all three | e.g. `terrarium-webp` only |
| `--webp-method` | `6` | WebP effort; `4` is 8x faster and 1 % larger, used from now on |
| `--shore` | none | folder of swissALTI3D tiles; merged where the lake bed has no data |
| `--min-zoom`, `--max-zoom` | `10`, `17` | pyramid range, 256 px zoom levels |

Production settings for a lake with shore:

```sh
.venv/Scripts/python pipeline/prototype.py <lake zip> --name <lake> \
    --sizes 256 --encodings terrarium-webp --webp-method 4 --shore cache/swissalti3d
```

With `--shore`, both rasters are reprojected onto the same tile grid; the lake
bed wins wherever it has data, the terrain model fills the rest.

Results and the reasoning behind the format choice:
[prototype-results.md](prototype-results.md). The chosen pack format is
specified in [format.md](format.md); the production pipeline will write only
that variant **(planned)**.

Check the output by decoding a few tiles and comparing them with the source
(the prototype results describe the check that was run). A conversion that
produces no tiles, or elevations outside the plausible range for the lake,
must not be published.

## 4. Publish

Release assets carry the data; the repository carries only code.

`outlines.py` writes the outline of every water body into one GeoJSON file:
the extent of the lake-bed grid read at 10 m, specks and pinholes under
0.02 km² removed, simplified to 8 m (Douglas-Peucker), reprojected to WGS84.
Apps draw it on a 2D map and use it to find the lake of a dive site (see
[format.md](format.md)). Source grids are split into files; reading each file
at 10 m has to round its size up, otherwise a strip is lost at every file
seam and the lake falls apart along it.

`make_manifest.py` recomputes every water level, hard-links each archive as
`build/<release>/upload/ch-<lake>-r<revision>.pmtiles` (and the outlines as
`outlines-r<revision>.geojson`) and writes
`build/<release>/upload/manifest.json`. Then:

```sh
gh release create v0 --repo <owner>/submersion-bathymetry-pack \
    --prerelease --title "<title>" --notes "<notes with attribution>"
.venv/Scripts/python pipeline/publish.py --release v0 --repo <owner>/submersion-bathymetry-pack
```

`publish.py` uploads only archives and outlines the release does not hold yet
(or holds with a different size) and replaces `manifest.json` last, so the manifest
never points at a missing file. Running `make_manifest.py` and `publish.py`
again while `build_all.py` is still working publishes the lakes finished so
far.

- `v0` is the first release with every Swiss lake. It is a prerelease and the
  manifest says `"prototype": true`: format and URLs may still change.
- Early single-lake tests are tagged `proto-<lake>-<n>`; they may be deleted.
- Production releases **(planned)** are tagged by date (`2026.12.0`), carry
  one archive per water body named `<country>-<lake>-r<revision>.pmtiles`, and
  a `manifest.json` (see [format.md](format.md)). The app reads
  `releases/latest/download/manifest.json`.
- An asset must be below 2 GiB, and a release holds at most 1000 assets.
- Release assets serve HTTP range requests, which the app uses to read single
  tiles. They do not send CORS headers, so a browser build cannot read them
  directly (open point in prototype-results.md).

## 5. Keep it current (planned)

A scheduled GitHub Actions workflow will, once a week:

1. list the lakes of every source (`fetch_swisstopo.py --list` and its
   counterparts) and compare each lake's checksum or update date with the last
   manifest;
2. fetch and convert only the lakes that changed;
3. publish a new release whose manifest points to the new archives and keeps
   the URLs of unchanged ones, so the app downloads only what changed.

## Licences and attribution

Every source keeps its own licence. The manifest lists licence and attribution
per source, and the app shows the attribution for the data on screen.

| Source | Licence | Attribution to show |
|---|---|---|
| swisstopo swissBATHY3D, swissALTI3D | OGD, free use with attribution | (c) swisstopo |
| Land Kärnten, Tiefenmodell Wörthersee | CC BY | Land Kärnten, data.gv.at; note that the data was modified (reprojected, resampled, tiled) |
| TIWAG Achensee (planned) | CC BY 4.0 | TIWAG - Tiroler Wasserkraft AG, data.gv.at; licence link; note that the data was modified (reprojected, resampled, tiled) |

Only original data from the publishers is used, never derived products from
third parties with restrictive licences.
