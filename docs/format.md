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
  "release": "2026.12.0",
  "sources": [
    { "id": "swissbathy3d", "attribution": "(c) swisstopo", "license": "OGD", "url": "https://www.swisstopo.admin.ch/" }
  ],
  "waters": [
    {
      "id": "ch-walensee",
      "name": "Walensee",
      "country": "CH",
      "sourceId": "swissbathy3d",
      "bbox": [9.10, 47.10, 9.37, 47.14],
      "waterLevelM": 419.0,
      "sourceDatetime": "2023-01-01T00:00:00Z",
      "minZoom": 9,
      "maxZoom": 16,
      "asset": { "url": "https://.../ch-walensee-r1.pmtiles", "size": 0, "sha256": "..." }
    }
  ]
}
```

- `bbox` is WGS84: west, south, east, north.
- `waterLevelM` is a fixed reference level for the water body (metres above
  sea level). Depth = `waterLevelM` - elevation.
- Asset URLs are absolute and carry a revision, so an unchanged water body is
  never uploaded again; the app detects changes by `sha256`.
