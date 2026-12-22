# Pack format (draft, schema version 0)

This document is the contract between the pipeline and the app. Anything not
written here is not guaranteed.

## Tiling

- Tile scheme: Web Mercator XYZ (EPSG:3857), as used by web maps.
- Tile size: to be decided in the prototype (256 or 512 px).
- Zoom range per water body: `minZoom` (whole water body on a few tiles) to
  `maxZoom` (native source resolution, not coarsened). At 47 degrees north with
  512 px tiles: z16 is about 0.8 m per pixel, z17 about 0.4 m.
- Overview levels are averaged from the next finer level. Only tiles that
  contain data are stored.

## Tile content

- Value: elevation above sea level in metres, for lake bed and the shore ring.
- Cells without data are marked as nodata (encoding below).
- Encoding: to be decided in the prototype between
  - Terrarium (`elevation = R * 256 + G + B / 256 - 32768`, lossless PNG or
    WebP), and
  - UInt16 with a per-water-body offset and scale, Deflate-compressed.

## Archive

One PMTiles v3 archive per water body. Its metadata repeats the water body id,
source id and pack release.

## Manifest

`manifest.json` (attached to every release, reachable as
`releases/latest/download/manifest.json`):

```json
{
  "schemaVersion": 0,
  "release": "v0",
  "generated": "2026-12-13",
  "prototype": true,
  "outlines": { "url": "https://.../releases/download/v0/outlines-r1.geojson", "size": 0, "sha256": "..." },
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
  `make_manifest.py` stops when a source lacks one of these fields or one of
  the links is not https.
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
- `prototype: true` marks a release whose format and URLs may still change.
- Asset URLs are absolute and carry a revision per file (`<id>-r<n>`): a
  file keeps its URL while its bytes stay the same and gets a new one when
  they change, so a URL never serves two different files. The app detects
  changes by `sha256`.
- `outlines` points at one GeoJSON `FeatureCollection` with the outline of
  every water body: one `Feature` per water, `id` = the water's `id`,
  `properties.name`, geometry a WGS84 `MultiPolygon` (islands as holes),
  simplified to about 8 m and rounded to 1e-5 degrees. It is the lake-bed
  extent, so it follows the water line of the survey. Use it to draw lakes on
  a 2D map and to find the lake of a point; `bbox` is only a quick
  pre-filter (a long lake can cross its whole bbox diagonally). About 0.7 MB
  for release v0. Built by `pipeline/outlines.py`.
