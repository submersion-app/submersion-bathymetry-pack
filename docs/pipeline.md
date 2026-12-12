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
| Fetch | `pipeline/fetch_swisstopo.py` | `cache/<source file>.zip` | no (ignored) |
| Convert | `pipeline/prototype.py` | `build/<lake>-*.pmtiles`, `build/<lake>-report.json` | no (ignored) |
| Publish | `gh release` | release assets | no, release only |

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
    --resolution 2 --margin 1000                       # 108 tiles, 110 MB
.venv/Scripts/python pipeline/fetch_swissalti3d.py <lake zip> --dry-run   # size only
```

The ring is the lake's grid extent plus `--margin` metres. For each tile only
the newest survey year is downloaded, checked against the server's SHA-256.

### Austria (planned)

Candidate sources are listed in
[submersion-app/submersion#1511](https://github.com/submersion-app/submersion/issues/1511).
Each needs its own fetch step, because every publisher uses a different portal,
format and reference system.

| Water | Publisher | Status |
|---|---|---|
| Achensee (0.5 m) | TIWAG, via data.gv.at | Listed under CC BY 4.0, but the portal currently has no download URL for any of its files (checked 12.12.2026); requested from the publisher. |
| Wörthersee (1 m) | Land Kärnten, via data.gv.at | not yet checked |
| Bodensee (1 m) | Land Vorarlberg (VoGIS) | not yet checked; overlaps the swisstopo data |

Before adding a source, record in this document: where the files come from,
the licence and required attribution, the coordinate reference system, the
vertical reference, the cell size, and how a new revision can be detected.

## 3. Convert

Production build (one archive per water body, constant memory):

```sh
.venv/Scripts/python pipeline/build_water.py \
    cache/swissbathy3d_walensee_2056_5728.esriasciigrid.zip \
    --name walensee --shore cache/swissalti3d          # writes build/walensee.pmtiles
```

`build_water.py` processes the finest level in blocks of 16 x 16 tiles and
reads only the source grids that overlap each block, so Bodensee needs no more
memory than Walensee. It writes Terrarium WebP (method 4), 256 px tiles, z10
to z17, plus `build/<name>-report.json`. The read window of every block is
snapped to the source pixel grid; without that, GDAL shifts the source by a
fraction of a pixel. Compared with the in-memory prototype, 99.3 % of the
pixels agree within 5 cm; the rest sit on the edge of the surveyed area.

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

```sh
gh release create <tag> --repo <owner>/submersion-bathymetry-pack \
    --prerelease --title "<title>" --notes "<notes with attribution>"
gh release upload <tag> build/<lake>-256-terrarium-webp.pmtiles \
    --repo <owner>/submersion-bathymetry-pack
```

- Prototype releases are tagged `proto-<lake>-<n>` and marked as prerelease.
  They are for tests only and may be deleted.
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
| TIWAG Achensee (planned) | CC BY 4.0 | TIWAG - Tiroler Wasserkraft AG, data.gv.at; licence link; note that the data was modified (reprojected, resampled, tiled) |

Only original data from the publishers is used, never derived products from
third parties with restrictive licences.
