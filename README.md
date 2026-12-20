# submersion-bathymetry-pack

Builds and publishes a bathymetry pack for inland waters: lake-bed and shore
elevation from open, official sources, converted once into a single tile pyramid
that [Submersion](https://github.com/submersion-app/submersion) can stream for
its 3D lake view.

> Status: work in progress (prototype). The format is not stable yet.

## Why

The global models Submersion uses (GMRT, EMODnet, ETOPO) do not cover inland
lakes such as those in Switzerland or Austria. National agencies publish very
detailed lake-bed models (down to 0.5 m), but as large per-lake archives in
different raster formats, coordinate systems and vertical references. This
repository does that preparation once, so the app only has to read one common
format and new regions need no app code. Background:
[submersion-app/submersion#1511](https://github.com/submersion-app/submersion/issues/1511).

## Output format (draft)

- One [PMTiles](https://github.com/protomaps/PMTiles) archive per water body,
  published as a GitHub release asset.
- Web Mercator XYZ tiles (EPSG:3857). Each source keeps its native detail: the
  maximum zoom follows the source resolution (about z16 for 1 m, z17 for 0.5 m
  data); coarser overview levels are averaged from it.
- Tile content: elevation above sea level in metres (lake bed and a ring of
  shore terrain in one surface). The shore ring reaches 1 km from the water;
  beyond it the tiles have no data, so the terrain ends in a line that follows
  the lake. The water surface level of each water body is
  listed in the manifest; depth = water level - elevation.
- `manifest.json` at `releases/latest/download/manifest.json` lists every water
  body with its bounding box, water level, source, licence, attribution, asset
  URL, size and SHA-256.

Details: [docs/format.md](docs/format.md).

## How it is built

Downloading the original data, converting it and publishing the result is
documented step by step in [docs/pipeline.md](docs/pipeline.md). Measurements
from the prototype are in [docs/prototype-results.md](docs/prototype-results.md).

## Sources

| Region | Source | Licence | Attribution |
|---|---|---|---|
| Switzerland | swisstopo swissBATHY3D | OGD (free use, attribution required) | (c) swisstopo |
| Switzerland (shore) | swisstopo swissALTI3D | OGD (free use, attribution required) | (c) swisstopo |
| Austria, Wörthersee | Land Kärnten, Tiefenmodell (1m) | CC BY | Land Kärnten, data.gv.at |
| Austria, Danube | viadonau, Sohlgrundaufnahmen der Donau (0.5 m) and KWD 2020 | CC BY 4.0 | viadonau, data.gv.at |
| Germany, Brandenburg | LfU Brandenburg, Seenvermessung (depth bands, interpolated) | dl-de/by-2-0 | Landesamt für Umwelt Brandenburg (LfU), Seenvermessung, Stand 22.09.2025 |
| Germany, Brandenburg (shore) | GeoBasis-DE/LGB, DGM1 | dl-de/by-2-0 | GeoBasis-DE/LGB |
| Finland | Syke, lake soundings (triangulated) and Ranta10 water levels | CC BY 4.0 | Suomen ympäristökeskus (Syke) |

Further sources are added one conversion stage at a time; how to add one is
described in [docs/pipeline.md](docs/pipeline.md#adding-a-source).
Only official original data is used, never derived products with restrictive
licences.

## Licence

Code: GPL-3.0 (see [LICENSE](LICENSE)). Data in the releases keeps the licence
of its source, listed per source in the manifest; attribution is mandatory.
