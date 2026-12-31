# Pack format (schema version 1)

This document is the contract between the pipeline and the app. Anything not
written here is not guaranteed. The manifest is also described, field by
field, by [manifest.schema.json](manifest.schema.json) (JSON Schema); the
checker validates every release against it before it is published.

## Tiling

- Tile scheme: Web Mercator XYZ (EPSG:3857), as used by web maps.
- Tile size: 256 px.
- Zoom range per water body: `minZoom` (whole water body on a few tiles) to
  `maxZoom` (the level that fits the detail of the source; 15, 16 or 17 so
  far). At 47 degrees north z15 is about 3.3 m per pixel, z16 about 1.6 m
  and z17 about 0.8 m.
- Overview levels are averaged from the next finer level. Only tiles that
  contain data are stored.

## Tile content

- Value: elevation above sea level in metres, for lake bed and the shore ring.
- Encoding: Terrarium (`elevation = R * 256 + G + B / 256 - 32768`) in
  lossless WebP.
- Cells without data are black, RGB (0, 0, 0), which reads as -32768 m.

## Archive

One PMTiles v3 archive per water body. Its metadata repeats the water body id,
source id and pack release.

## Manifest

`manifest.json` (attached to every dated release, reachable as
`releases/latest/download/manifest.json`):

```json
{
  "schemaVersion": 1,
  "release": "2026.12.28",
  "generated": "2026-12-28",
  "outlines": { "url": "https://.../releases/download/2026.12.28/outlines.geojson", "size": 0, "sha256": "..." },
  "sources": [
    { "id": "swissbathy3d", "name": "swissBATHY3D", "attribution": "© swisstopo",
      "license": "Open Government Data (OGD), free use with attribution",
      "licenseUrl": "https://www.swisstopo.admin.ch/en/terms-of-use-free-geodata-and-geoservices",
      "url": "https://www.swisstopo.admin.ch/en/height-model-swissbathy3d" },
    { "id": "swissalti3d", "name": "swissALTI3D", "attribution": "© swisstopo",
      "license": "Open Government Data (OGD), free use with attribution",
      "licenseUrl": "https://www.swisstopo.admin.ch/en/terms-of-use-free-geodata-and-geoservices",
      "url": "https://www.swisstopo.admin.ch/en/height-model-swissalti3d" }
  ],
  "waters": [
    {
      "id": "ch-walensee",
      "name": "Walensee",
      "country": "CH",
      "sourceId": "swissbathy3d",
      "shoreSourceId": "swissalti3d",
      "bbox": [9.10, 47.10, 9.37, 47.14],
      "waterLevelM": 418.7,
      "sourceDatetime": "2022-01-01T00:00:00Z",
      "minZoom": 10,
      "maxZoom": 17,
      "asset": { "url": "https://.../releases/download/v0/ch-walensee-r1.pmtiles", "size": 0, "sha256": "..." }
    }
  ]
}
```

- `schemaVersion` is 1. `release` is the tag of the release the manifest
  belongs to, a date (`2026.12.28`, then `2026.12.28.2` for a second one on
  the same day), and `generated` is that date. `waters` is sorted by `id`.
- Schema version 0 is the same manifest with `"prototype": true` and
  `"schemaVersion": 0`. It is published at one address only,
  `releases/download/v0/manifest.json`, for app builds that were installed
  before the dated releases; each release replaces it (see
  [releases.md](releases.md)). Nothing else differs between the two forms.
- A reader ignores fields it does not know. A field is only added, never
  given a new meaning, without a new schema version.
- `country` is the ISO 3166-1 alpha-2 code the water is listed under, and the
  water's `id` starts with it in lower case. `countries` (optional) lists
  every country a border water lies in, e.g. `["CH", "DE", "AT"]` for the
  Bodensee; `country` always counts, whether the list repeats it or not. A
  water without the field lies in `country` only. Every code is two
  upper-case letters: the app rejects the whole manifest for any other, so
  the checker and `make_manifest.py` stop on one. An app that does not know
  the field ignores it.
- `bbox` is WGS84: west, south, east, north, of the lake-bed data. The
  archive also holds a shore ring around it, up to 1 km from the water, cut
  along that distance so it follows the lake.
- `waterLevelM` is a fixed reference level for the water body (metres above
  sea level), read from the water surface in swissALTI3D (see
  [pipeline.md](pipeline.md#water-level)). Depth = `waterLevelM` - elevation.
- `shoreSourceId` names the source of the shore terrain, if any; its
  attribution must be shown as well. Waters without shore terrain omit it.
- Each entry of `sources` carries what a complete credit needs: `attribution`
  (the short credit line for the map), `license` (name and the change note),
  `licenseUrl` (link to the licence text) and `url` (link to the data set).
  The credit line alone does not hold the links; apps show the two links
  next to it (a list of sources). The manifest is the only place the app
  reads them from, so a credit can be corrected by publishing a new
  manifest, without a new revision of any archive (the `attribution` stored
  inside an archive is only a fallback for other PMTiles viewers).
  `check_catalogue.py` fails when a source lacks one of these fields or one
  of the links is not https, and nothing is released then.
  What an app has to show with them is listed in
  [pipeline.md](pipeline.md#what-an-app-has-to-show): the credit line of every
  source of the water on screen, and a list of sources with the licence and
  the data set as links.
  The licences differ per source. The waters of the Mecklenburg-Vorpommern
  source (`de-mv-*`) are share-alike (CC BY-SA 3.0): their `license` and
  `attribution` say so, and an app keeps that statement with the credit.
- `bedSurvey` (optional) says that the lake bed was not surveyed area-wide
  but interpolated from sparse soundings, e.g.
  `{"method": "single-beam echo sounding ...", "lineSpacingM": 50,
  "interpolated": true}`. Large forms are reliable; features smaller than
  `lineSpacingM` are missing or smoothed. A bed interpolated from depth
  contours or bands gives `contourIntervalM` (their spacing in depth)
  instead of `lineSpacingM`. Apps may label such a lake as an
  interpolated depth map. Waters without the field come from area-wide
  surveys (multibeam or laser).
- `elevationReference` (optional, rivers): `"mean-water-flattened"` means the
  heights are shifted so that mean water is flat at `waterLevelM`; depths are
  right, absolute heights are not.
- Asset URLs are absolute. An archive lives in an archive store (a
  pre-release of this repository: `v0`, `v0-b`, `v0-c`, or one tagged
  `store-...`) and carries a revision in its name (`<id>-r<n>.pmtiles`): a
  file keeps its URL while its content stays the same and gets a new one
  when it changes, so a URL never serves two different files, and a
  published file is never changed or deleted. The app detects changes by
  `sha256`.
- `outlines` points at one GeoJSON `FeatureCollection` with the outline of
  every water body: one `Feature` per water, `id` = the water's `id`,
  `properties.name`, geometry a WGS84 `MultiPolygon` (islands as holes),
  simplified to about 8 m and rounded to 1e-5 degrees. It is the lake-bed
  extent, so it follows the water line of the survey. Use it to draw lakes on
  a 2D map and to find the lake of a point; `bbox` is only a quick
  pre-filter (a long lake can cross its whole bbox diagonally). Features
  are sorted by `id`. About 13.7 MB for 1,954 waters. The file is attached
  to the dated release as `outlines.geojson`; each water's outline is kept
  in `catalogue/outlines/<id>.geojson`.
