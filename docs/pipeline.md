# How the pack is built

This is the runbook for producing the bathymetry pack: where the source data
comes from, how it is downloaded and converted, and how the result is
published. It is written so that someone new to the repository (or the
Submersion maintainers, should they take it over) can reproduce every step.

> Status: the pack is released from a committed catalogue by a workflow
> ([releases.md](releases.md)); no dated release has been cut yet (as of
> 2026-12-31), so the published manifest is still the one in the `v0`
> pre-release. Building a lake is still done on a maintainer's machine with
> the steps below.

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
| Austria (fetch + convert) | `pipeline/build_at.py` | `build/<release>/at-<lake>.pmtiles`, `-level.json` | no (ignored) |
| Danube (fetch + convert) | `pipeline/build_donau.py` | `build/<release>/at-donau-<section>.pmtiles`, `-level.json` | no (ignored) |
| Brandenburg (fetch + convert) | `pipeline/build_bb.py` | `build/<release>/de-<lake>.pmtiles`, `-level.json` | no (ignored) |
| Wales (fetch + convert) | `pipeline/build_wales.py` | `build/<release>/gb-<lake>.pmtiles`, `-level.json` | no (ignored) |
| Norway (fetch + convert) | `pipeline/build_no.py` | `build/<release>/no-<lake>.pmtiles`, `-level.json` | no (ignored) |
| Azores (fetch + convert) | `pipeline/build_az.py` | `build/<release>/pt-<lake>.pmtiles`, `-level.json` | no (ignored) |
| Rhineland-Palatinate (fetch + convert) | `pipeline/build_rp.py` | `build/<release>/de-<lake>.pmtiles`, `-level.json` | no (ignored) |
| Finland (fetch + convert) | `pipeline/build_fi.py` | `build/<release>/fi-<lake>.pmtiles`, `-level.json` | no (ignored) |
| France (fetch + convert) | `pipeline/build_fr.py` | `build/<release>/fr-<lake>.pmtiles`, `-level.json` | no (ignored) |
| Lake outlines | `pipeline/outlines.py` | `build/<release>/outlines.geojson` | no (ignored) |
| Water level, manifest | `pipeline/water_level.py`, `pipeline/make_manifest.py` | `build/<release>/upload/` | no (ignored) |
| Test in the app | `pipeline/serve_local.py` | serves `build/<release>/upload/` with range requests | no |
| Publish (the previous way) | `pipeline/publish.py` (uses `gh`) | release assets | no, release only |
| Check the catalogue | `pipeline/check_catalogue.py` | a list of problems, or none | the catalogue is |
| Assemble a release | `pipeline/assemble.py` | `manifest.json`, `outlines.geojson` | no (built from the catalogue) |
| Release | `pipeline/release.py`, run by `.github/workflows/release.yml` | a dated release, and `v0/manifest.json` | no, release only |

Short version, everything for Switzerland. The last two commands publish the
previous way: **do not run them after the first dated release**, they replace
`v0/manifest.json` from the local folder. A lake goes in through the
catalogue ([releases.md](releases.md)). One that is published this way before
the first dated release has to be added to the catalogue too, or that release
stops.

```sh
.venv/Scripts/python pipeline/build_all.py --release v0          # hours; resumes if interrupted
.venv/Scripts/python pipeline/outlines.py --release v0           # minutes
.venv/Scripts/python pipeline/make_manifest.py --release v0 \
    --base-url https://github.com/<owner>/submersion-bathymetry-pack/releases/download/v0
.venv/Scripts/python pipeline/publish.py --release v0 --repo <owner>/submersion-bathymetry-pack
```

The scripts import each other, so run them as `python pipeline/<script>.py`
from the repository root (not with `python -I`).

Code, documentation and the catalogue (`catalogue/`) are committed. Source
data and archives never go into git; `.gitignore` excludes `cache/`,
`build/`, `*.zip` and `*.pmtiles`.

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
already present with the right checksum. No script checks for updates yet:
`--list` prints the date swisstopo last updated each lake, and the same header
would let an update check detect a new revision without downloading the file.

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
entry as it is.

Shore terrain comes from the BEV ALS DTM (`bev_shore.py`), for every water
with a `shoreSourceId` in its config:

- The BEV publishes the airborne laser terrain model with 1 m cells as one
  GeoTIFF per 50 km square (EPSG:3035, named after the square's south-west
  corner, internally tiled with overviews), several GB each and in several
  editions. The newest edition of every square is taken from the
  data.gv.at catalogue (cached in `cache/at/bev_dtm_tiles.json`).
- Only 1 km chunks within reach of the water are read, over HTTP range
  requests (GDAL `/vsicurl/`), about 2.5 s each and six at a time. Each is
  reprojected to the water's own CRS (build_water.py reads shore terrain in
  the lake's CRS) and kept in `cache/at/shore/<id>/`.
- Heights are above the Adriatic like the Austrian lake and river data: over
  Wörthersee the model shows the water at 439.89 m, 0.3 m below the
  publisher's reference level.
- Licence CC BY 4.0, credit "© BEV, CC BY 4.0". The BEV product page shows
  only a copyright notice, so this was confirmed in writing by BEV customer
  service on 2026-12-21 (ticket IN-0066193): free external use under the
  standard licence CC BY 4.0, no further permission, credit "© BEV, CC BY
  4.0".

The Austria-wide 10 m model on data.gv.at ("Digitales Geländemodell (DGM)
Österreich", dataset d88a1246-9684-480b-a480-ff63286b35b7) comes as one
deflate-compressed 1.96 GB GeoTIFF in a zip, which cannot be read in parts.

The source CRS is always given as an EPSG code instead of being read from the
file: the Wörthersee GeoTIFF describes MGI / Austria GK M31 without the datum
shift to WGS84, and read as it is, it lands up to about 100 m off.

| Water | Publisher | Status |
|---|---|---|
| Wörthersee (1 m) | Land Kärnten, via data.gv.at, CC BY | Built, with BEV shore terrain. GeoTIFF in a 52 MB zip, EPSG:31258, heights above the Adriatic (Gebrauchshöhen), survey October 2017. Reference level 440.2 m stated by the publisher. A 0.25 m COG (920 MB) exists as well. |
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

Every section and the Donaukanal get a 1 km shore ring from the BEV ALS DTM
(see Austria above). Its heights get the same shift as the river bed: each
1 km chunk takes its river km on a 25 m grid from the same markers, so the
banks meet the flattened water and the land tilts by the same at most 0.05 %.

Heights in the Austrian sources refer to the Adriatic, the Swiss ones to
LN02. This does not matter for depths, because each water's level is given in
the same datum as its data, but absolute elevations of Austrian and Swiss
waters are not directly comparable to the decimetre.

### Germany: Brandenburg

- Publisher: Landesamt für Umwelt Brandenburg (LfU), Referat W14; data kept
  by the Landesvermessung (LGB, Dezernat 42).
- File: `seenvermessung.zip` (250 MB), one shapefile of depth-band polygons
  for 258 lakes and lake sections, documentation in `dok/`. Catalogue entry
  in the GDI-DE catalogue, id `25516a21-3e7d-45ab-999f-62ab45354056`.
- Licence: Datenlizenz Deutschland – Namensnennung 2.0. The documentation
  asks for source and date of the data; the licence adds the licence with a
  link and a note that the data was changed ("Landesamt für Umwelt
  Brandenburg (LfU), Seenvermessung, Stand 22.09.2025, dl-de/by-2-0, Daten
  geändert").
- Survey: single-beam echo sounding 1995-2014 (IaG 1995-2007, GFZ 2009-2014,
  LANAPLAN), lines about 50 m apart, published as depth bands of 1 or 2 m
  (field `SPOT` = depth at the outer edge of a band, 0 at the shore line).
  There is no grid; the shore line and the bands refer to mean water.
- CRS EPSG:25833. Field `DGM2` is the height of the lake centre in the DGM2
  of 2012, which the documentation names as the water level.
- Shore terrain: DGM1 of the LGB, 1 km tiles
  `https://data.geobasis-bb.de/geobasis/daten/dgm/tif/dgm_33<E km>-<N km>.zip`,
  dl-de/by-2-0 ("© GeoBasis-DE/LGB, dl-de/by-2-0, Daten geändert", the
  form the LGB terms of use ask for), heights DHHN2016. Tiles exist only for
  Brandenburg (404 elsewhere), so lakes on the border get shore terrain on
  the Brandenburg side only.

```sh
.venv/Scripts/python pipeline/build_bb.py --release v0 --list          # lakes, max depth
.venv/Scripts/python pipeline/build_bb.py --release v0                 # all, a few hours
.venv/Scripts/python pipeline/build_bb.py --release v0 --min-depth 10  # lakes >= 10 m
.venv/Scripts/python pipeline/build_bb.py --release v0 de-helenesee    # one lake
# four processes in parallel (the time goes into tile downloads):
for i in 0 1 2 3; do .venv/Scripts/python pipeline/build_bb.py --release v0 --shard $i/4 & done; wait
```

What `build_bb.py` does per lake:

1. Groups the polygons by lake number and name (`SEE_KZ`, `SEENAME`). Names
   repeat (several "Haussee"), so a repeated name gets the lake number
   appended to its id, e.g. `de-haussee-800019...`.
2. Rasterises the bands at 2.5 m and interpolates the depth between the band
   edges: a pixel in band *i* gets
   `d_i + (d_next - d_i) * d_out / (d_out + d_in)`, with the distances to the
   shallower and the deeper neighbouring area. Without this the lake bed
   would be a staircase of flat terraces. A part of a band that touches no
   deeper band (the deepest band, the bottom of a side basin) is a pit: it
   deepens by half a band step towards its centre. The cell size 2.5 m
   divides the 25 m lake mask and the 10 m outline grid, which read the grid
   in whole cells.
3. Fetches the DGM1 tiles within 1.1 km and stores them as deflate GeoTIFFs
   in `cache/de/bb/dgm/tif/` with the CRS set to plain EPSG:25833. Some tiles
   declare "EPSG:25833 + DHHN2016", others only EPSG:25833, and rasterio
   refuses to merge the two.
4. Takes the water level from DGM1 (most common 0.1 m bin over the lake, as
   for Switzerland), because the shore terrain comes from DGM1 and the two
   must meet at the water line. It falls back to `DGM2` from the survey only
   when the peak is weak (share below 0.5); a difference of 1 m or more is
   logged as a warning. Borker See: DGM1 38.85 m with a clear peak, `DGM2`
   33.85 m, exactly 5 m off and most likely a typo in the survey table.
   Checked: Helenesee 38.65 m against `DGM2` 38.83 m, Großer Stechlinsee
   59.95 m against 59.97 m.
5. Builds the archive with `build_water.py --crs EPSG:25833 --max-zoom 16`.
   z16 is about 1.5 m per pixel here; finer levels would only enlarge the
   interpolated surface (Stechlinsee 9.9 MB at z17, 3.7 MB at z16).
6. Writes the level file (`"method": "published"`) with the survey date,
   surveyor, both water levels and `bedSurvey`, which `make_manifest.py`
   copies into the manifest so the app can tell an interpolated lake bed from
   a multibeam grid (see [format.md](format.md)).

What the data can and cannot show: basins, slopes, sills and drop-offs that
cross several survey lines are there, in the right place. Anything smaller
than the line spacing (single rocks, wrecks, narrow channels, a ledge in a
wall) is missing or smeared into a gentle bump, and a steep wall may sit some
tens of metres off. It is a map of the large forms, not of dive targets.

Run time: about 4 minutes to read the shapefile once, then 30 s to 2 min per
lake plus the DGM1 downloads.

### Germany: Mecklenburg-Vorpommern

- Publisher: Landesamt für Umwelt, Naturschutz und Geologie
  Mecklenburg-Vorpommern (LUNG MV), FIS Gewässer. "Standgewässer:
  Tiefenflächen" (layer `sg_tf`; metadata record
  `9297986c-07e3-427d-9165-5dd830ed8ebf` on metaver.de, creation 2018, revision
  2025-08-20 in the catalogue): 8143 depth-step polygons of 859 surveyed lakes
  (about 95 % of the lake area of the state, lakes over 10 ha almost
  completely), through the WFS
  `https://umweltkarten.lung-mv.de/dienste/wg_gewaesser` (layers `sg_tf`,
  depth lines `sg_tl`, maximum depth `sg_tmax`). Fields `SEE_GN` (name),
  `SEE_SP` (lake key of the Seekataster, unique), `SEE_LAWA`, `TIEFE_VON`,
  `TIEFE_BIS` (steps of 1 m, 0.5 m or 0.25 m). The metadata sheet gives
  "Quelle: TIN aus Rohdaten": the LUNG cut the bands from a TIN of the survey
  data; the survey method and dates are not stated.
- CRS: the service's default is EPSG:5650 (ETRS89 / UTM 33N with the zone
  number in front of the easting, 33 321 224 for 321 224). Checked by
  requesting one feature in EPSG:5650, 25833 and 4326: the 5650 easting is the
  25833 easting plus 33 000 000, and the 4326 position matches the lake. The
  build requests `srsName=EPSG:25833`.
- Shore terrain and water level: DGM1 of the LAiV MV (1 m, 2 km tiles,
  EPSG:25833, DHHN2016, float32 GeoTIFF "gtiff" of the ATOM service
  `https://www.geodaten-mv.de/dienste/dgm_atom`, dataset
  `ca268792-s2q1-4a39-b34c-9ec5bf9a4469`, tiles named
  `dgm1_33_<E km>_<N km>_2`), CC BY 4.0, credit "© GeoBasis-DE/M-V <year of the
  last data delivery>". Tiles exist only for the state (404 elsewhere), so lakes
  on the border get shore terrain on the Mecklenburg-Vorpommern side only.
- The lake surface in this DGM1 is one exact height (Breiter Luzin: 99 % of the
  cells at 84.20 m). `build_mv.py` therefore slides a 0.1 m window over 0.01 m
  bins instead of using fixed 0.1 m bins, which would split a peak lying on a
  bin edge (share 0.53 at 84.25 m); a lake without a window holding half of
  the cells is skipped.

**Licence (share-alike, unlike the rest of the pack).** Read on 2026-12-22:

- AGB für den Bezug von Geodaten und Geodaten-Diensten des LUNG M-V,
  `https://www.umweltkarten.mv-regierung.de/agb_lung_de.pdf` (the host did not
  answer from the build machine; read in the Internet Archive copy of the same URL): "Für das Kartenportal Umwelt MV
  (https://www.umweltkarten.mv-regierung.de/script/) gilt: Alle Daten sowie
  deren Darstellung in Karten, Bildern, Texten, Tabellen, Grafiken unterliegen
  der freien Lizenz Creative Commons CC BY-SA 3.0
  (http://creativecommons.org/licenses/by-sa/3.0/de/legalcode ). Bei
  Weiterverarbeitung der Daten ist folgender Quellenvermerk zu verwenden:
  Quelle: © LUNG MV (CC BY-SA 3.0). Eine Vervielfältigung, Verbreitung und
  öffentliche Zugänglichmachung, auch auszugsweise, ist mit Quellenangabe
  gestattet."
- Metadata sheet `fisg_sg_tl.pdf` and `fisg_sg_tf.pdf` of the layers (same
  host, Internet Archive copies): "Rechte: LUNG MV (CC BY-SA 3.0)".
- Catalogue records (metaver.de CSW, read live): "Creative Commons
  Namensnennung - Weitergabe unter gleichen Bedingungen (CC-BY-SA)",
  "Quellenvermerk: LUNG MV Jahr", licence link
  `https://www.opendefinition.org/licenses/cc-by-sa`. The catalogue names no
  version; the AGB and the metadata sheets name 3.0, and the AGB links the
  German legal code (3.0 DE).
- The Open Data download of the layer
  (`https://umweltportal.mv-regierung.de/download/wasser/fis_gewaesser/gewaesser/sg/sg_tf_dl.zip`)
  could not be reached from the build machine (connection timeout); the build
  uses the WFS.
- Not to be confused with the separate LUNG service "Tiefenkarten der Seen in
  Mecklenburg-Vorpommern" (GeoPortal MV), which carries other terms (private
  use only, no passing on to third parties). Only the `wg_gewaesser` layers
  above are used.

How the credit is meant to meet the licence (a working reading of CC BY-SA, the
legal code itself was not reviewed; not legal advice): *attribution* (BY): the
publisher's own form "© LUNG MV (CC BY-SA 3.0)", the licence with a link to its
legal code in `licenseUrl`, and a note that the data was changed ("Daten
geändert (modified)": rasterised, interpolated, reprojected, tiled), in the
`attribution` and `license` fields of the source `lung-mv-tiefenflaechen`.
*Share-alike* (SA): both fields say that the archives derived from these data
are made available under CC BY-SA 3.0, with the link. Consequences:

- The archives of the waters of this source (`de-mv-*`) are an adaptation of
  the LUNG data and are CC BY-SA 3.0, with their shore ring of CC BY 4.0 data
  (compatible; its credit stays in the `attribution`). Everything else in the
  pack keeps its own licence; the `de-mv-*` waters are the only share-alike
  ones. An app that shows or redistributes them must keep both credits and the
  share-alike statement, and a derived data set of these archives (not the app
  that merely displays them) must again be CC BY-SA 3.0 or a licence the legal
  code names as compatible.
- The credit gives "© LUNG MV (CC BY-SA 3.0)" as the AGB asks. The version
  3.0 comes from the AGB and the metadata sheets; the catalogue record names
  none (see above).
- The AGB's general "Nutzungsrecht" paragraph speaks of a "einfaches, nicht
  übertragbares Nutzungsrecht" for acquirers of data; the CC BY-SA sentence
  quoted above is the one the AGB gives for the Kartenportal data. No
  confirmation from the LUNG was requested (metadata contact: the LUNG,
  Abteilung 3, Dezernat 320).

```sh
.venv/Scripts/python pipeline/build_mv.py --release v0 --cache cache/de_mv --prepare   # once: 450 MB layer, split per lake
.venv/Scripts/python pipeline/build_mv.py --release v0 --cache cache/de_mv --list
# six processes side by side (the time goes into tile downloads and build_water):
for i in 0 1 2 3 4 5; do .venv/Scripts/python pipeline/build_mv.py --release v0 --cache cache/de_mv --shard $i/6 & done; wait
```

What `build_mv.py` does per lake: rasterises the bands at 2.5 m (5 m when the
2.5 m grid would exceed 40 million cells: Müritz, Schweriner See) and
interpolates with `build_bb.interpolate`; the deepest band's pits grow by the
whole step, so the deepest cell is the published `TIEFE_BIS`. Then it fetches
the DGM1 tiles within 1.1 km, takes the water level (above), writes lake bed
elevation = level - depth and runs `build_water.py --crs EPSG:25833
--max-zoom 16`. A lake under 2 ha (`MIN_AREA_M2`) or without a clear level is
skipped.

Result of the first full run (22.12.2026, six shards, about 2.5 h with a warm
DGM1 cache): of 859 lakes, 796 were built (927 MB in total, the largest
archive 20 MB; 621 are 3 m or deeper, 202 are 10 m or deeper), 57 are under
2 ha and left out, and 6 have no clear level (the share of DGM1 cells within
0.1 m of the peak is 0.45 to 0.50: Flachsee 28040, Großer See 27141, Großer
Strumminsee, See bei Warnkenhagen, Sprockfitz, Waldsee im Forst Gramzow). 12
built lakes have a share between 0.54 and 0.70 (Großer Krebssee, Borgermoor,
Horstsee, Breesensee and others); their level is the median of the cells in
the best window and may be off by a few decimetres. Checked: Schaalsee 72 m
deep, level 35.0 m (the Wikipedia value is 34.8 m, a Zarrentin source says
35 m); Breiter Luzin 59 m, 84.2 m; Müritz 31 m, 61.8 m; Kummerower See 0.58 m.
`check_mv_ring.py` found the 900 m shore ring complete for 784 of 796 lakes. The
other 12 lie at the state border, where the neighbouring state's DGM1 does not
exist: Schaalsee 21 % of the ring missing (Schleswig-Holstein side), Lankower
See 17 %, Langhagensee 16 %, Großer Mechowsee 11 %, Goldensee 6 %, Ziernsee,
Großer Palitzsee and Kleiner Mechowsee 2 to 3 %, Sewekowsee 1 %, and Großer
Mützelburger See, Großer Brückentinsee and Carwitzer See under 1 %. A second
method (the tiles of the archives) gave the same list. For a few lakes the deepest band ends above the
LUNG's maximum depth (`sg_tmax`), e.g. Langhagensee 6 m against 7.3 m: the
level file carries both (`maxDepthM`, `surveyMaxDepthM`).

### Wales: NRW lake bathymetry

- Publisher: Natural Resources Wales, "Welsh Lakes Bathymetry Data"
  (data.gov.uk, NRW_DS102203): surveys of 74 Welsh lakes collated by NRW,
  UKCEH and UCL from documentary and electronic sources (from 1902 on, the
  quality varies), as 0.5 m depth-band polygons. Licence Open Government
  Licence, acknowledging the source and NRW's copyright; credit "Contains
  Natural Resources Wales information © Natural Resources Wales and Database
  Right. All rights Reserved. Centre for Ecology & Hydrology © UKRI (CEH).
  © ENSIS-ECRC, University College London." DataMapWales, which serves the
  data, lists the licence as "not specified"; NRW's own record above states
  it.
- Access: WFS `https://datamap.gov.wales/geoserver/geonode/ows`, layer
  `geonode:nrw_wales_lakes_bathy_poly` (1'323 polygons, EPSG:27700, fields
  `lakes_id`, `lake_name` without "Llyn", `depth_interval` like "(0.5,1]");
  4'791 spot depths in `..._bathy_pts` are not used.
- Shore and water level: Welsh Government LiDAR DTM 2020-2023 (1 km tiles,
  1 m, EPSG:27700, OGL), listed with download links in the WFS layer
  `geonode:welsh_government_lidar_tile_catalogue_2020_2023`.

```sh
.venv/Scripts/python pipeline/build_wales.py --release v0 --list
.venv/Scripts/python pipeline/build_wales.py --release v0
```

The bands are rasterised on a 2.5 m grid and interpolated with
`build_bb.interpolate`, the deepest band capped at its lower edge. The
LiDAR leaves water surfaces unflattened, so the water level is the most
common 0.1 m bin over the lake (20 m off the shore) only when it holds half
of the values, otherwise the median when 60 % lie within 0.5 m of it (as
for Norway). 18 lakes are below the 2 ha outline minimum and left out.
The bands are cut from rasters of 2 to 60 m, so every outline is stepped; a
lake from a raster coarser than 10 m is kept only when it is at least 10 m
deep (Tegid 30 m and Cwellyn 60 m cells stay, five shallow ponds such as
Coron, a rectangle, are left out).
Built at z16 with the LiDAR tiles as shore terrain.

### Norway: NVE depth maps

- Publisher: Norges vassdrags- og energidirektorat (NVE), "Innsjødatabase,
  Dybdekart" (Geonorge metadata 9285f93e-d6d7-498c-a289-35700d795fc1),
  licence NLOD 1.0, credit "Inneholder data under Norsk lisens for
  offentlige data (NLOD) tilgjengeliggjort av NVE".
- Access: the ArcGIS REST service
  `https://kart.nve.no/enterprise/rest/services/Innsjodatabase2/MapServer`
  (no key, 2'000 features per request, paged): layer 4 lists the 686 lakes
  with a depth map (survey year and method, contour interval), layer 2 holds
  27'886 depth contours of 526 lakes, layer 5 the lake polygons with islands
  and the NVE's height in whole metres. 159 depth maps exist only as scanned
  paper maps (`digitaltprodukt` "Skannet fra papirkart") and are left out.
- Surveys date from about 1900 (hand lead) to 2020 (echo sounder); the
  contour interval runs from 1 to 50 m. Quality differs a lot: Mjøsa was
  sounded by hand in 1900 with contours every 20 m.
- Shore and water level: Kartverket's national DTM, 1 m, CC BY 4.0, credit
  "© Kartverket", over its WCS `https://wcs.geonorge.no/skwms1/wcs.hoyde-dtm-nhm-25833`
  (coverage `nhm_dtm_topo_25833`, EPSG:25833, no key), read in 1 km chunks
  at 2 m (enough for z15, a quarter of the 1 m download) within 1 km of the
  lake, except chunks wholly over water.

```sh
.venv/Scripts/python pipeline/build_no.py --release v0 --list --min-depth 30
.venv/Scripts/python pipeline/build_no.py --release v0 --min-depth 30
.venv/Scripts/python pipeline/build_no.py --release v0 118   # one lake (vatnLnr)
```

The contours cut the lake surface (5 m grid) into regions; a region's band
is the shallowest contour that makes up at least 5 % of its edge, counted
over direct neighbours (the shore counts as 0 m; a contour that grazes a
region for a cell or two does not set its band), and
`build_bb.interpolate` interpolates between neighbouring contours as for the
Brandenburg depth bands. A pit below the deepest contour is capped at the
NVE's stated maximum depth when that is deeper than the contour. The water
level is the most common 0.1 m bin of the DTM over the lake (20 m off the
shore), as for Brandenburg; a lake flown in parts can differ by a few
decimetres, so when no bin holds half of the values the median is taken if
60 % lie within 0.5 m of it. Built at z15 with the DTM chunks as shore
terrain; `bedSurvey` names the survey and the contour interval
(`contourIntervalM`).

- Ids are `no-<name>-<vatnLnr>`; ø, æ, đ, ŋ and ŧ are spelled o, ae, d, n
  and t, since they do not decompose.

### Portugal: Azores crater lakes

- Publisher: Secretaria Regional do Ambiente e Ação Climática, Governo dos
  Açores (SRAAC). "Batimetria das Lagoas" (metadata
  2827d9cb-7bfd-45b7-8cad-0ae35f6a9d5f): 42'465 depth contours of the lakes,
  surveyed by contractors about 2001, WFS layer
  `el-bat:EL.ContourLine_Batimetria_Lagoas` on
  `https://wssig3.azores.gov.pt/geoserver`, CC BY 4.0. "Lagoas" (metadata
  fd254cb9-0181-40ee-8e49-1a1ed5ddb7c2): the 97 lakes with name and water
  surface elevation in whole metres from the 1:25 000 map, INSPIRE layer
  `hy-p:HY.PhysicalWaters.StandingWater`, CC BY 4.0. Credit "© SRAAC/GRA".
- The contours carry no lake name: a contour belongs to the lake polygon
  that holds most of a sample of its vertices, or, as a depth line just
  outside the slightly smaller 1:25 000 polygon, to a polygon within 50 m
  (elevation-valued lines there are terrain above the water and stay out).
  Depths are rounded to 0.1 m, and lines under 0.5 m (shore lines, stray
  decimals) are dropped: the outline is the shore.
- Pitfalls: the WFS 2.0 shapefile export writes lat/lon (the build swaps it
  back when the file's extent says so); the server refuses Python's default
  user agent; on Pico and Flores (Caiado, Capitão, Lomba) the values are bed
  elevations, not depths: the highest contour is taken as the water level
  and stray zeros are dropped. These tops lie 6 to 11 m below the map's
  whole-metre elevations on both islands; the survey's own level is kept.
- No shore terrain: the Azores terrain models (10 m per island, 50 cm
  regional) restrict access and forbid commercial use without written
  consent.

```sh
.venv/Scripts/python pipeline/build_az.py --release v0 --list
.venv/Scripts/python pipeline/build_az.py --release v0
```

The contours are banded and interpolated as for Norway (`build_no.py`,
5 m grid, z15). The water level is the lake's published elevation, so
absolute heights are good to about a metre; depths do not depend on it.

### Germany: Rhineland-Palatinate (Laacher See)

- Lake bed: "Multibeam bathymetry processed data (NORBIT WBMS entire
  dataset) from 2021, Laacher See, Germany" by Albers, Vandorpe and De
  Batist (Univ. Gent, VLIZ), PANGAEA, https://doi.org/10.1594/PANGAEA.997464,
  CC BY 4.0. `LaacherSee_1m.tif` (28 MB, MD5 in the config), depths in metres
  below the water level, WGS84, surveyed 13-14 September 2021. It covers
  about 84 % of the lake: the vegetated nearshore zone (down to about 2 m)
  was not surveyed.
- Shore and water level: DGM1 of LVermGeo RLP, 1 km tiles, EPSG:25832,
  heights DHHN2016, dl-de/by-2-0 with the credit "©GeoBasis-DE /
  LVermGeoRP<year>, dl-de/by-2-0, www.lvermgeo.rlp.de [Daten bearbeitet]".
  File names carry the tile's year (`dgm1_32_<E km>_<N km>_1_rp_<year>.tif`);
  `build_rp.py` reads them from the state-wide Metalink list
  `meta4/dgm1_tif_07.meta4`.

```sh
.venv/Scripts/python pipeline/build_rp.py --release v0
```

The water level is the most common 0.1 m bin of DGM1 over the surveyed area
(275.55 m, share 0.6), as for Brandenburg. The whole water surface is the
DGM1 cells within 0.15 m of it that connect to the survey; the unsurveyed
nearshore zone (17 % of the surface) is filled by triangulating the surveyed
cells within 15 m of it with the shore line at depth 0. Built at z17 with
the DGM1 tiles as shore terrain.

### Finland: Syke lake soundings

- Publisher: Finnish Environment Institute (Suomen ympäristökeskus, Syke).
  Licence CC BY 4.0
  (`https://www.syke.fi/fi/ymparistotieto/kayttolupa-ja-vastuut`): name the
  licensor and the data ("Lähde: Syke"). Ranta10 is based on the topographic
  database of the National Land Survey (MML), so its credit adds MML.
- Soundings: `luotauspisteet.zip` (140 MB), about 8 million points of about
  1'900 survey areas, fields `SyvMittaus` (survey id), `Syvyys_m` (depth),
  `MuutosPvm` (record change date, not the survey date). Taken with an echo
  sounder along survey lines some 50 to 100 m apart.
- Depth areas: `syvyysalue.zip` (220 MB), polygons per survey area; their
  union is the surveyed lake surface (`SyvMitta_1` name, `JarviTunnu` lake
  number; 54 areas lack it, it is then the survey id without its last
  segment).
- Water level: `ranta10jarvet.zip` (340 MB), Syke's lake polygons from the
  topographic database of the National Land Survey, field `korkeus_m`
  (heights in N2000; checked on Päijänne, whose name still carries its N60
  level). A large lake is split into parts with their own value; the part
  whose polygon holds most of the soundings is used, and the run says so
  when the soundings span parts with other levels.
- CRS EPSG:3067 (ETRS-TM35FIN). All three files come from
  `https://wwwd3.ymparisto.fi/d3/gis_data/spesific/` without registration.
- Not covered: Päijänne and Pielinen have no survey area; of Saimaa and
  Kallavesi only single basins or bays are surveyed.
- No shore terrain yet: the National Land Survey's 2 m terrain model
  (CC BY 4.0) needs a registered API key. Copernicus GLO-30 is open but a
  30 m surface model (trees and buildings), too coarse for a shore ring.

```sh
.venv/Scripts/python pipeline/build_fi.py --release v0 --list     # survey areas, depth, coverage
.venv/Scripts/python pipeline/build_fi.py --release v0 --min-depth 20 --min-coverage 0.3
.venv/Scripts/python pipeline/build_fi.py --release v0 35.393.1.001.000   # one area
```

`--min-coverage` is the share of the 25 m cells touching the lake surface
that hold at least one sounding. With 20 m and 0.3 about 220 areas
(2'060 km²) are built. The soundings are triangulated (linear Delaunay)
together with every shore cell at depth 0 on a 2.5 m grid; a harmonic
fill was tried and rejected, because each sounding became a small spike.
Bays without soundings become flat triangles. Archives are built at z16
without shore terrain, with `bedSurvey` in the level file.

- Ids are `fi-<name>-<survey id>` (`fi-kuusvesi-1412001001000`): the survey
  id is always appended, so an id stays the same when a later edition adds
  another area of the same name. An area without a name is called
  "Järvi <lake number>".
- Soundings that are marked deleted, blank, negative or deeper than 120 m
  are dropped; the run prints how many.
- An area is skipped when `outlines.py` would find no part of 2 ha or more
  in its grid; the build runs the same outline code before publishing it.
- With `--shard`, fill the cache first with one run without it (`--list` is
  enough), so parallel runs do not download and extract the same files.

### France: OFB lake soundings

- Publisher: Office français de la biodiversité (OFB, formerly Onema),
  dataset "Bathymétrie plans d'eau" on data.gouv.fr
  (`https://www.data.gouv.fr/datasets/bathymetrie-plans-deau`). Licence
  Ouverte 2.0 (Etalab): name the source and the date of its last update
  (2023-08-01); a change note is not required but given.
- File: `points_bruts_bathy_20161020.zip` (15 MB), one tab-separated text
  file (UTF-8 with BOM, decimal comma) of 1'513'412 raw soundings of 206
  lakes and reservoirs, fields `code_gene` (water body code), `nom_bdcarthage`
  (name), `dtg_bathy` (survey date, missing for about half), `lon`, `lat`
  (WGS84) and `prof` (depth in metres), surveyed 2002 to 2013.
- The depths refer to the water level on the survey day, which is not
  given. On a reservoir it can differ by metres from the level used here,
  so `bedSurvey` says so for every water that BD TOPO marks as a reservoir
  (`nature` "Retenue...") or whose name starts with Barrage, Retenue or
  Complexe.
- Raw data: some soundings lie far from their lake (up to 400 km, about
  8'300 of the Retenue de l'Estrade), a few depths are negative or far off
  (133 m in a reservoir some 20 m deep).
- Lake outline: IGN BD TOPO over the Géoplateforme WFS
  (`https://data.geopf.fr/wfs/ows`, no key), Licence Ouverte 2.0. The water
  surfaces of layer `BDTOPO_V3:surface_hydrographique` form the outline: a
  reservoir in a valley is mapped partly as lake and partly as river
  surface (Grandval: only half of its soundings lie in the lake polygon).
  Name and kind come from layer `BDTOPO_V3:plan_d_eau`, whose
  `altitude_moyenne` is empty for the lakes checked.
- Water level: IGN RGE ALTI through the Géoplateforme altimetry service
  (`https://data.geopf.fr/altimetrie/1.0/calcul/alti/rest/elevation.json`,
  resource `ign_rge_alti_wld`, no key, at most 5 requests per second,
  5'000 points per request), Licence Ouverte 2.0. RGE ALTI holds lakes flat,
  so the median of 300 points inside the outline is the level; it differs
  from published lake altitudes by a few metres on some lakes (Gérardmer
  663.0 m, often given as 660 m). Depths do not depend on it: they are the
  level minus the stored elevation, which is the sounded depth.
- CRS EPSG:2154 (Lambert-93) for the build.
- No shore terrain: RGE ALTI 1 m is a download of about 7 GB per département.

```sh
.venv/Scripts/python pipeline/build_fr.py --release v0 --list     # lakes, depth, area, coverage
.venv/Scripts/python pipeline/build_fr.py --release v0 --min-depth 5 --min-coverage 0.15
.venv/Scripts/python pipeline/build_fr.py --release v0 A4305683   # one lake (code_gene)
```

Per lake the build

1. keeps the soundings within 25 km of their median point and asks BD TOPO
   for the water surfaces in their extent; the surfaces holding at least
   0.5 % of them (and 20 or more) form the outline, the grid reaches at
   most 500 m beyond the soundings, and soundings more than three cells
   (7.5 m) outside the outline are dropped,
2. drops a sounding that differs from the median of its neighbours within
   30 m by more than 3 m, 30 % of that median and four robust standard
   deviations of the neighbours (steep walls keep their soundings),
3. keeps the lake surface within 250 m of a sounding, so a river arm that
   was never surveyed does not show as 0 m deep; the shore at depth 0 is
   still the edge of the whole surface, so the cut leaves cells beyond the
   soundings empty instead of sloping to 0 m,
4. takes the water level as above and skips the lake when fewer than half
   of the points lie within 0.25 m of it (a reservoir RGE ALTI caught while
   it was being filled or drained),
5. triangulates like Finland (`soundings.py`, shared with `build_fi.py`)
   and builds at z16 without shore terrain. `bedSurvey.lineSpacingM` is
   estimated per lake: twice the distance from a lake cell to its nearest
   sounding that 90 % of the lake stays within (the median hides the gaps,
   because soundings crowd along the shore and where zigzag lines meet).

- Ids are `fr-<OFB name>-<code_gene>` (`fr-lac-de-gerardmer-a4305683`); the
  shown name is the BD TOPO `toponyme` (with accents), else the OFB name.
- The WFS is read in pages of 500 features (sorted by `cleabs`); a box in a
  dense river network can hold more than 500 water surfaces.
- `--min-coverage` is measured on the surface as built (clipped to the box
  and the 250 m reach), in 25 m blocks.
- WFS and altimetry answers are cached in `cache/fr/` per lake and request
  (the file name holds a hash of the box or the points), so a changed
  outline asks again; delete the folder to ask everything again.
- The level file records the dropped soundings (`droppedOutside`,
  `droppedOutliers`), the BD TOPO ids of the outline and `reservoir`.

Before adding a source, follow the checklist in
[Adding a source](#adding-a-source) and record the facts in this section.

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

Before the first tile is written, `warp_check.py` compares, on a coarse grid
over every block, where the warp reads the source from with where the point
transformation puts it. The build stops when the two differ by more than 1 m
anywhere within the extent of the data or one grid step around it (50 m at
z17, 200 m at z15), so that a lake smaller than a step is checked as well.

GDAL chooses the transformation by location, and past the edge of a system's
area of use the warp can leave out the datum shift without a warning. That
happened to Lake Constance up to revision r3: the area of use of EPSG:2056
ends at 47.81 degrees north, so the northern end lay about 180 m off, with a
gap along the edge
([issue 23](https://github.com/submersion-app/submersion-bathymetry-pack/issues/23)).
The swisstopo grids are therefore built with `LV95` from `prototype.py`,
which is EPSG:2056 with swisstopo's datum shift written out.

The check does not notice a system that is wrong in both ways, which moves a
whole lake evenly. For that, compare the shoreline with a map such as
OpenStreetMap.

### All lakes

`build_all.py` runs fetch, shore fetch, water level and build for every lake
swisstopo lists (or the lakes named on the command line), smallest archive
first, into `build/<release>/`. A lake whose archive and level file already
exist is skipped, so a stopped run continues where it left off. It stops
before the next lake when `cache/` holds more than `--cache-limit-gb`
(default 9 GB).

### Reproducible archives

A build gives the same file, byte for byte, on the machines it has been
compared on: Windows and Linux with Python 3.12 and the pinned packages. CI
repeats the comparison on Linux for every pull request. Two parts of
`pipeline/archive.py` see to that:

- **The gzip byte.** The PMTiles writer wraps the root directory, every leaf
  directory and the metadata in gzip, and a gzip header names the operating
  system it was written on. That byte follows the machine and the Python
  version: it is 10 in every published archive (all 1,954 were read on
  2026-12-28), and elsewhere for example 3 (Linux), 19 (macOS) or 255
  (Python 3.14). `build_water.py` sets it to 10 in the finished archive.
- **The content checksum** (`contentSha256`). A SHA-256 over what an archive
  holds (its tiles, the header fields that describe them and the metadata)
  and not over how it is wrapped. Two archives with the same content have
  the same content checksum even if their gzip bytes differ. The exact
  definition is at the top of `pipeline/archive.py`.

One thing stays open. The bytes after each gzip header are written by the
machine's deflate library, and a Python built against another one (zlib-ng,
for example) can compress the same directory to different bytes. On such a
machine the file checksum differs although the content checksum is the same.
That is what the content checksum is for: it says whether the lake itself
changed. `make_manifest.py` does not use it yet. It compares file checksums
(see [Revisions](#revisions)), so on such a machine it would give an
unchanged lake a new revision.

```sh
.venv/Scripts/python pipeline/archive.py build/v0/ch-rotsee.pmtiles
# {"file": "ch-rotsee.pmtiles", "size": 5166942, "sha256": "...", "contentSha256": "...", "gzipOsBytes": [10]}
```

CI proves it on every pull request: it builds the Rotsee from the swisstopo
data and compares the result with the published `ch-rotsee-r3.pmtiles`
(`pipeline/check_reproducible.py`). To run the same check by hand:

```sh
rm -f build/ci/ch-rotsee.pmtiles build/ci/ch-rotsee-level.json   # or nothing is rebuilt
rm -rf cache/swissalti3d/rotsee                                  # fetched again, 22 MB
.venv/Scripts/python pipeline/build_all.py --release ci rotsee
.venv/Scripts/python pipeline/check_reproducible.py build/ci/ch-rotsee.pmtiles \
    --sha256 c84e5daf95b843494628d6c516f334c9676836a660f1875f703fa5bf45be0760 \
    --published https://github.com/submersion-app/submersion-bathymetry-pack/releases/download/v0/ch-rotsee-r3.pmtiles
```

The first two lines matter. `build_all.py` skips a lake whose archive and
level file exist, so without the first a second run compares the old archive
and reports success whatever was changed. The build merges every terrain
tile in the lake's folder, so without the second a tile left over from an
earlier version of the fetch script would go into the result. CI starts from
an empty folder each time.

When the two differ, it says where. For files of one size it lists the
differing bytes and the part of the archive each lies in; for files of
different sizes, the parts whose sizes differ. Either way it says whether
the content or only the wrapper changed, and if the content did, which
header fields, metadata entries and tiles (counted by zoom level).

The check also fails when swisstopo publishes a newer edition of the Rotsee
data. Then the content differs although the pipeline did not change, and
every pull request fails until the check knows the new archive:

1. Make sure it is the data: rerun the Rotsee job of the last CI run on
   `main`. If it passed before and now reports that the content differs, the
   data changed and the pull request is not the cause. GitHub reruns a job
   for 30 days; after that, run the check by hand on `main`, on Windows or
   Linux with Python 3.12 and the pinned packages. A failure on any other
   machine proves nothing: nobody has compared a build there, so the machine
   itself can be the cause.
2. Rebuild the Rotsee on such a machine, with the commands above. Do not
   publish it yet.
3. In one pull request, set `PUBLISHED_SHA256` in `.github/workflows/ci.yml`
   to the checksum of the new file and `PUBLISHED_URL` to the address it
   will have (`ch-rotsee-r4.pmtiles` after `r3`), and change the command
   above. The Rotsee job passes only if the runner builds the same bytes. It
   compares checksums and downloads the published file only to explain a
   difference, so it can pass before the file is published.
4. When it passes, publish that file as the next revision, as for any
   [updated water](#revisions), and merge. In this order no revision is
   published that CI cannot rebuild; its name could not be used again.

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
specified in [format.md](format.md); the production build, `build_water.py`,
writes only that variant (see [3. Convert](#3-convert)).

Check the output by decoding a few tiles and comparing them with the source
(the prototype results describe the check that was run). A conversion that
produces no tiles, or elevations outside the plausible range for the lake,
must not be published.

## 4. Publish

Release assets carry the data. The repository carries the code and the
catalogue: the list of lakes, their outlines and the sources
(`catalogue/`), from which every release's manifest is assembled.

**How the pack is released is described in [releases.md](releases.md):** a
workflow checks the catalogue, assembles `manifest.json` and
`outlines.geojson`, and publishes them as a dated release marked Latest.

The rest of this section describes the previous way, which built the
manifest from a local build folder and overwrote it in the `v0`
pre-release. Its scripts (`make_manifest.py`, `publish.py`) are kept until
the command that adds a lake to the catalogue replaces them. **Do not
publish with them after the first dated release:** they would overwrite
`v0/manifest.json` from a local folder, and the catalogue would not know the
lake. Their rules for revisions and credits still hold and move to the new
command.

`outlines.py` writes the outline of every water body into one GeoJSON file:
the extent of the lake-bed grid read at 10 m, specks and pinholes under
0.02 km² removed, simplified to 8 m (Douglas-Peucker), reprojected to WGS84.
Apps draw it on a 2D map and use it to find the lake of a dive site (see
[format.md](format.md)). Source grids are split into files; reading each file
at 10 m has to round its size up, otherwise a strip is lost at every file
seam and the lake falls apart along it.

`make_manifest.py` recomputes every water level, hard-links each archive as
`build/<release>/upload/<id>-r<revision>.pmtiles` (and the outlines as
`outlines-r<revision>.geojson`), choosing each revision as described in
[Revisions](#revisions), and writes `build/<release>/upload/manifest.json`.
Then:

```sh
gh release create v0 --repo <owner>/submersion-bathymetry-pack \
    --prerelease --title "<title>" --notes "<notes with attribution>"
.venv/Scripts/python pipeline/publish.py --release v0 --repo <owner>/submersion-bathymetry-pack
```

`publish.py` uploads only archives and outlines the release does not hold yet
(or holds with a different SHA-256, or with no digest that GitHub reports) and
replaces `manifest.json` last, so the manifest never points at a missing file.
Running `make_manifest.py` and `publish.py` again while `build_all.py` is
still working publishes the lakes finished so far.

A GitHub release holds at most 1000 assets (the upload fails with HTTP 422
"file_count limited to 1000 assets per release"), so a pack of more than about
1000 waters spreads over several releases. `v0` keeps `manifest.json`, the
outlines and the first countries; further releases (`v0-b`, created like `v0`)
hold the rest. Pass `--extra-release no-,gb-,pt-=<URL of that release>` to
`make_manifest.py` (repeatable): waters whose id starts with one of the
prefixes are staged under that URL, and the manifest lists their absolute asset
URLs, which the app reads as they are. `publish.py` sends each asset to the
release its URL names.

- `v0`, `v0-b` and `v0-c` are pre-releases that hold the 1,954 archives
  published before the dated releases (5.2 GB). They are archive stores now:
  they take no more files, and no file in them is changed or deleted. App
  builds installed before the dated releases read
  `https://github.com/submersion-app/submersion-bathymetry-pack/releases/download/v0/manifest.json`;
  each release keeps that file in step, in schema version 0 form.
- Early single-lake tests are tagged `proto-<lake>-<n>`; they may be deleted.
- Dated releases are tagged by date (`2026.12.28`, then `2026.12.28.2`) and
  carry `manifest.json` and `outlines.geojson` (see [format.md](format.md)).
  The app reads `releases/latest/download/manifest.json`.
- An asset must be below 2 GiB, and a release holds at most 1000 assets.
- Release assets serve HTTP range requests, which the app uses to read single
  tiles. They do not send CORS headers, so a browser build cannot read them
  directly (open point in prototype-results.md).

### Revisions

Every published file carries its own revision: `<id>-r<n>.pmtiles`, and
`outlines-r<n>.geojson`. The app caches tiles by URL, so a file whose bytes
change must get a new name; a file whose bytes stay the same should keep its
name, so neither the upload nor the app's download is repeated.

`make_manifest.py` does this by itself. It reads the manifest that is
published now (`--previous`, default `<base-url>/manifest.json`) and compares
the SHA-256 of every file with it:

| Case | Name | Uploaded by `publish.py` |
|---|---|---|
| Same SHA-256 as published | unchanged (e.g. stays `ch-rotsee-r3`) | no |
| Different SHA-256 | next revision of this file only (`de-helenesee-r1` -> `-r2`) | yes |
| Not in the published manifest | `-r1`, or the next free revision if the release already holds files of this name | yes |

"Next" means one above the highest revision of that file in the published
manifest and among the assets of the release (`--published`, derived from a
GitHub release `--base-url`; it lists them with `gh`). So a water that was
dropped and added again, or a file an aborted `publish.py` uploaded without
its manifest, never has its name reused for other bytes.

It prints the three counts at the end ("files: 35 unchanged, 1 changed, 2
new"); check them before publishing. An unexpectedly high "changed" count
means a rebuild changed bytes that should not change (a different library
version, other build settings) and every app user would download those
waters again.

- **Adding waters:** build them into the `build/<release>/` folder that holds
  the published waters, run `outlines.py` (the outlines file changes, so it
  gets the next revision too), `make_manifest.py` and `publish.py`.
- **Updating a water** (new survey, new edition of a source, pipeline fix):
  rebuild only that water into the same folder (delete its `.pmtiles` and
  `-level.json` first, the build scripts skip waters that exist), then the
  same three steps. Only that water and the outlines are uploaded.
- **A release that does not exist yet:** pass `--previous none --published
  none`, and every file starts at `-r1`. For a release that exists but has no
  manifest, pass only `--previous none`: its assets are still looked up, so a
  file may start above `-r1`. If the manifest cannot be read (offline, a
  mistyped URL) `make_manifest.py` stops instead of starting over at `-r1`.
- `publish.py` skips an asset only when the release reports the same SHA-256
  digest as the manifest; an asset with a different or no digest is uploaded
  again. The rule above (changed bytes never keep a name) still holds, so a
  re-upload of an unchanged name only happens for a missing digest.
- Old revisions stay for good. A dated release keeps naming the archives it
  was cut with, and a rollback makes the app read it again
  ([releases.md](releases.md#rolling-back)), so no published archive or
  outlines file is ever deleted. That holds for a file no manifest lists too,
  such as one an aborted publish uploaded: it is what tells a later build
  where to continue counting.

### Before publishing: test in the app

Serve the staged folder locally and point a Submersion debug build at it:

```sh
.venv/Scripts/python pipeline/make_manifest.py --release v0 \
    --base-url http://127.0.0.1:8765 \
    --previous https://github.com/submersion-app/submersion-bathymetry-pack/releases/download/v0/manifest.json \
    --published submersion-app/submersion-bathymetry-pack@v0
.venv/Scripts/python pipeline/serve_local.py build/v0/upload --port 8765
# in the Submersion checkout:
flutter run -d windows --dart-define=LAKE_MAP=true \
    --dart-define=LAKE_PACK_MANIFEST_URL=http://127.0.0.1:8765/manifest.json
# Android over USB: adb reverse tcp:8765 tcp:8765, then flutter run -d <device> ...
```

`serve_local.py` answers range requests (Python's `http.server` does not) and
sends CORS headers, so the web build can be tested too. `--previous` and
`--published` point at the real release, so the file names are the ones that
will be published. Afterwards run `make_manifest.py` again with the real
`--base-url` before `publish.py`: the manifest holds absolute URLs.

Checklist (do not publish a water that fails one):

1. The build finished without error and wrote archive, report and level file.
2. `elevation_range_m` in the report is plausible: lowest point about
   water level minus maximum depth, highest point the shore ring.
3. The water level matches a published mean or the survey's own value
   within a few decimetres; `modeShare` in the level file is 0.5 or more.
4. In the app: the lake appears in the lake list and on the map, the depth at
   the deepest point matches the source, the shore meets the water line
   without a step or a gap, and the attribution names every source.
5. `outlines.py` ran after the last build; `make_manifest.py` refuses to
   stage when an outline is missing.

## Licences and attribution

Every source keeps its own licence. The manifest lists licence and attribution
per source, and the app shows the attribution for the data on screen.

| Source | Licence | Attribution to show |
|---|---|---|
| swisstopo swissBATHY3D, swissALTI3D | OGD, free use with attribution | (c) swisstopo |
| Land Kärnten, Tiefenmodell Wörthersee | CC BY (no version given; the credit names both 4.0 and 3.0 AT, licence link 4.0) | Land Kärnten, data.gv.at, CC BY (version not stated: 4.0 or 3.0 AT), modified |
| BEV, ALS DTM 1 m (shore of the Austrian waters) | CC BY 4.0, confirmed by BEV customer service on 2026-12-21 (ticket IN-0066193) | © BEV, CC BY 4.0, modified |
| viadonau, Sohlgrundaufnahmen der Donau, KWD 2020 | CC BY 4.0 | viadonau, data.gv.at, CC BY 4.0, modified |
| LUNG MV, Standgewässer Tiefenflächen (lake bed, **share-alike**) | CC BY-SA 3.0 (DE legal code); the derived `de-mv-*` archives are shared under CC BY-SA 3.0 | © LUNG MV (CC BY-SA 3.0), Standgewässer Tiefenflächen, Daten geändert (modified); abgeleitete Archive dieser Gewässer / derived archives of these waters: CC BY-SA 3.0 |
| GeoBasis-DE/M-V (LAiV), DGM1 Mecklenburg-Vorpommern (shore, water level) | CC BY 4.0 | © GeoBasis-DE/M-V 2026, CC BY 4.0, Daten geändert (modified) |
| LfU Brandenburg, Seenvermessung | dl-de/by-2-0 | Landesamt für Umwelt Brandenburg (LfU), Seenvermessung, Stand 22.09.2025, dl-de/by-2-0, Daten geändert |
| GeoBasis-DE/LGB, DGM1 Brandenburg (shore) | dl-de/by-2-0 | © GeoBasis-DE/LGB, dl-de/by-2-0, Daten geändert |
| PANGAEA, Laacher See multibeam 2021 (Albers, Vandorpe, De Batist) | CC BY 4.0 | Albers, Vandorpe, De Batist (2026), PANGAEA, CC BY 4.0, modified |
| GeoBasis-DE / LVermGeoRP, DGM1 Rheinland-Pfalz (shore, water level) | dl-de/by-2-0 | ©GeoBasis-DE / LVermGeoRP2026, dl-de/by-2-0, www.lvermgeo.rlp.de [Daten bearbeitet] |
| Syke, lake soundings, depth areas and Ranta10 | CC BY 4.0 | Lähde: Syke, MML (Ranta10), CC BY 4.0, modified |
| SRAAC/Governo dos Açores, Batimetria das Lagoas and Lagoas | CC BY 4.0 | © SRAAC/GRA, Batimetria das Lagoas, Lagoas, CC BY 4.0, modified |
| NRW, Welsh Lakes Bathymetry Data | OGL v3.0 | Contains Natural Resources Wales information © Natural Resources Wales and Database Right. All rights Reserved. Centre for Ecology & Hydrology © UKRI (CEH). © ENSIS-ECRC, University College London. OGL, modified |
| Welsh Government LiDAR DTM 2020-2023 (shore, water level) | OGL v3.0 | Contains public sector information licensed under the Open Government Licence v3.0 (Welsh Government LiDAR), modified |
| NVE, Innsjødatabase Dybdekart | NLOD 1.0 | Inneholder data under Norsk lisens for offentlige data (NLOD) tilgjengeliggjort av NVE, modified |
| Kartverket, national DTM 1 m (shore, water level) | CC BY 4.0 | © Kartverket, CC BY 4.0, modified |
| OFB, Bathymétrie plans d'eau; IGN, BD TOPO and RGE ALTI | Licence Ouverte 2.0 | OFB, Bathymétrie plans d'eau (2023-08-01); IGN, BD TOPO, RGE ALTI; Licence Ouverte 2.0, modified |
| TIWAG Achensee (not available yet) | listed as CC BY | TIWAG - Tiroler Wasserkraft AG; the files have no download URL, requested from the publisher |

### How a credit is kept

The manifest's `sources` list is the only place apps read credits from. Each
entry holds everything a complete credit needs, and `make_manifest.py` stops
when one field is missing or a link is not https:

| Field | Holds | Shown by the app |
|---|---|---|
| `attribution` | the short credit line: the provider in the form the publisher asks for, the licence (code or name) and a note that the data was changed ("modified", "Daten geändert" for dl-de) | on the map, whenever the data is on screen |
| `license` | the licence name and what was changed | in the list of sources |
| `licenseUrl` | link to the licence text | in the list of sources, as a link |
| `url` | link to the data set | in the list of sources, as a link |

A water names its bed source in `sourceId` and its shore source in
`shoreSourceId`; the credits of both are shown. A credit is corrected by
publishing a new manifest (publishing always replaces it); no archive needs a
new revision, because the `attribution` stored inside an archive is only a
fallback for other PMTiles viewers. The release notes repeat every credit
with both links.

### What the licences ask for

A working summary for the credit line and the links; read the terms at the
source for every new source (some publishers ask for a fixed form, LGB, or for
source and date, LfU). It is not legal advice.

| Licence | The credit holds | Links |
|---|---|---|
| CC BY 4.0 | the provider as the publisher names it, a copyright notice if there is one, the licence name, a note that the data was changed | licence text; the data set where reasonable |
| dl-de/by-2-0 | the provider in the form the publisher asks for ("Quellenvermerk"), the licence name, "Daten bearbeitet" or "geändert" | licence text and data set |
| OGL v3.0 | the statement the provider gives, otherwise "Contains public sector information licensed under the Open Government Licence v3.0" | licence text |
| NLOD 1.0 | "Contains data under the Norwegian licence for Open Government data (NLOD) made available by <provider>" | licence text |
| Licence Ouverte 2.0 | the provider and the date of the last update of the data | licence text |
| CC BY-SA 3.0 (DE) | the provider's form ("© LUNG MV (CC BY-SA 3.0)"), the licence name, a note that the data was changed, and that the derived archives are shared under the same licence | licence text (legal code) |
| swisstopo OGD | (c) swisstopo | terms of use |

### What an app has to show

1. The credit line (`attribution`) of every source of the water on screen,
   bed and shore, wherever its data is drawn.
2. A list of sources reachable from the map, with for each source its name,
   the credit line, the licence (`license`) as a link to `licenseUrl` and the
   data set as a link to `url`.
3. The same for a pack taken offline.

Only original data from the publishers is used, never derived products from
third parties with restrictive licences.

## 5. Maintainer handbook

What a new maintainer needs beyond the steps above.

### Access and workflow

- The repository is `submersion-app/submersion-bathymetry-pack`. A release
  is cut by the Release workflow ([releases.md](releases.md)), not from a
  machine. The checker's `--network` flag and a dry run of the release only
  read, and need the GitHub CLI logged in (`gh auth login`).
- Changes go through pull requests: branch in a fork, push to the fork, open
  a PR against `main`. CI (`.github/workflows/ci.yml`) runs the tests and
  the Rotsee check described under
  [Reproducible archives](#reproducible-archives). It builds no other
  water, so run a changed build script on at least one of its waters before
  asking for review, and describe what was run in the PR.
- Tests live in `tests/` and need no network. Install them once with
  `python -m pip install -r requirements-dev.txt`, then run
  `python -m pytest` from the repository root.
- Source data and archives never go into git (`.gitignore` excludes
  `cache/`, `build/`, `*.zip`, `*.pmtiles`, `*.tif`). What is committed
  besides code and documentation: the catalogue (`catalogue/`, about 15 MB of
  small JSON files), and a small reference table that a build depends on,
  kept byte for byte with its checksum (`pipeline/data/`, see the Danube).
- Commits use the author's GitHub noreply address if the personal address
  should stay private.

### Adding a source

Brandenburg (`build_bb.py`, `waters_de_bb.json`) is the worked example of a
source without a grid; Austria (`build_at.py`, `waters_at.json`) of one that
ships a grid.

1. **Check the licence first.** It must allow redistribution of modified
   data, also commercially (CC BY, CC0, dl-de/by, dl-de/zero, OGL, NLOD,
   Licence Ouverte). Not acceptable: non-commercial (NC), no derivatives
   (ND), "scientific use only", or no licence at all. Share-alike (CC BY-SA)
   needs a decision first, because it binds the derived archive. Write down
   the exact licence text and where it was read.
2. **Record the facts** in section 2 of this document: publisher, download
   URL, licence and attribution text, CRS (as an EPSG code; do not trust the
   file), vertical datum, cell size or survey method, survey date, and how a
   new edition can be detected.
3. **Describe the source** in a `pipeline/waters_<region>.json`: a
   `sources` list (id, name, attribution, license, licenseUrl, url; see
   [how a credit is kept](#how-a-credit-is-kept)) that `make_manifest.py`
   copies into the manifest, plus what the build needs. Add the file name to
   the list in `make_manifest.py`; it stops when a field is missing, so a
   source cannot be published without a complete credit. Add a row to the
   table above.
4. **Write the build** as `pipeline/build_<region>.py`. It must end in what
   `build_water.py` reads: a zip with GeoTIFF or ESRI ASCII grids of
   elevation above sea level (not depth), nodata -9999, in one CRS. Then it
   calls `build_water.py --crs <EPSG> [--shore <folder>] [--max-zoom <z>]`
   and writes `build/<release>/<id>-level.json` with at least `id`, `name`,
   `country`, `sourceId`, `bbox` (WGS84), `waterLevelM`, `sourceDatetime`,
   `"method": "published"`, and `gridZip` + `crs` so `outlines.py` can draw
   the outline. Optional: `shoreSourceId`, `bedSurvey`,
   `elevationReference`, and `countries` for a water on a border (every
   country the water lies in, `country` first). The whole water counts, not
   only its surveyed part: a source can reach beyond the border, or stop
   short of it (Immalanjärvi), so check the water itself against the border.
   A map can hold a bay as a water of its own (OpenStreetMap does for the
   Russian end of Simpelejärvi), so look at the waters next to it as well.
   For a water that is in the catalogue, the catalogue decides, also when it
   lists no `countries`: change the list there. `make_manifest.py` warns when
   the level file has another one.
5. **Water level:** take it from the shore terrain model over the lake when
   there is one (the shore then meets the water line), otherwise from the
   publisher. Compare both and note the difference.
6. **Shore terrain:** use the regional open terrain model (DTM, not surface
   model), 1 or 2 m, and keep one folder per water (`build_water.py --shore`
   reads every `*.tif` in it; hard links avoid copies). Check that all tiles
   declare the same CRS.
7. **Maximum zoom:** z17 only for grids of 0.5 to 1 m with full coverage
   (multibeam); z16 for 1 to 2 m grids and for interpolated surveys.
8. Ids are `<country>-<name>` in lower case ASCII; they are part of the
   asset names and must not change once published.
9. Run the [checklist](#before-publishing-test-in-the-app). After the first
   dated release, add the waters through the catalogue
   ([releases.md](releases.md)) and do not run `publish.py`. Before it, run
   `outlines.py`, `make_manifest.py`, `publish.py`, and add the waters to the
   catalogue as well: the first dated release stops when `v0` lists a water
   that the catalogue lacks. Check the file counts `make_manifest.py` prints:
   only the new waters and the outlines may be "new" or "changed" (see
   [Revisions](#revisions)).
10. To update a water later, rebuild just that water; the same steps upload
    only it (see [Revisions](#revisions)).

### Pitfalls

- Run the scripts as `python pipeline/<script>.py` from the repository root,
  not with `python -I`: they import each other.
- `make_manifest.py` computes the SHA-256 of every archive and takes more
  than 10 minutes for the whole release.
- Release assets above 2 GiB are refused; a release holds at most 1000
  assets. A water that would exceed 2 GiB has to be split.
- Windows: `make_manifest.py` stages files as hard links, so `build/` and
  `upload/` must be on the same drive.
- A source file's CRS can be incomplete (Wörthersee: MGI without the datum
  shift, about 100 m off). Always pass `--crs`.
- A build that stops with "the warp from ... is ... m off" has a lake that
  reaches past the area of use of its system. Pass the system with its datum
  shift written out: a PROJ string with `+towgs84=`, with the parameters the
  publisher or EPSG gives, as `LV95` in `prototype.py` does.
- Terrain tiles of one publisher can declare different CRS variants (DGM1
  Brandenburg); normalise them before `build_water.py`.
