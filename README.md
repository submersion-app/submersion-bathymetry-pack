# submersion-bathymetry-pack

Builds and publishes a bathymetry pack for inland waters: lake-bed and shore
elevation from open, official sources, converted once into a single tile pyramid
that [Submersion](https://github.com/submersion-app/submersion) can stream for
its 3D lake view.

> Status: 1,954 lakes in eight countries. Releases are dated, and from the
> first one on the newest is always at `releases/latest`. None has been cut
> yet (as of 2026-12-31): today the manifest is at
> `releases/download/v0/manifest.json`, and
> `releases/latest/download/manifest.json` answers 404.

## Why

The global models Submersion uses (GMRT, EMODnet, ETOPO) do not cover inland
lakes such as those in Switzerland or Austria. National agencies publish very
detailed lake-bed models (down to 0.5 m), but as large per-lake archives in
different raster formats, coordinate systems and vertical references. This
repository does that preparation once, so the app only has to read one common
format and new regions need no app code. Background:
[submersion-app/submersion#1511](https://github.com/submersion-app/submersion/issues/1511).

## Output format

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
- `manifest.json` lists every water body with its bounding box, water level,
  source, licence, attribution, asset URL, size and SHA-256. Every dated
  release carries it, so from the first one on it is at
  `releases/latest/download/manifest.json`. Until then it is only at
  `releases/download/v0/manifest.json`, in schema version 0 form; each
  release then mirrors itself there ([docs/releases.md](docs/releases.md)).

Details: [docs/format.md](docs/format.md), and
[docs/manifest.schema.json](docs/manifest.schema.json) for the manifest.

## Releases

The list of lakes is committed in [catalogue/](catalogue/README.md), one
small file per lake. A release is cut by a workflow that checks the
catalogue, assembles the manifest from it and publishes it under the date as
its tag (`2026.12.28`). The archives themselves sit in separate pre-releases
(archive stores) and are never changed once published. How to cut a release,
what is checked and how to roll back:
[docs/releases.md](docs/releases.md).

## How it is built

Downloading the original data, converting it and publishing the result is
documented step by step in [docs/pipeline.md](docs/pipeline.md). Measurements
from the prototype are in [docs/prototype-results.md](docs/prototype-results.md).

## Sources

Every source keeps its own licence. The full list, with licence and the credit
to show, is in [docs/pipeline.md](docs/pipeline.md#licences-and-attribution);
the manifest of each release carries the same data (credit line, licence, a
link to the licence text and a link to the data set) for the app.

Further sources are added one conversion stage at a time; how to add one is
described in [docs/pipeline.md](docs/pipeline.md#adding-a-source).
Only official original data is used, never derived products with restrictive
licences.

## Licence

Code: GPL-3.0 (see [LICENSE](LICENSE)). Data in the releases keeps the licence
of its source, listed per source in the manifest; attribution is mandatory.
One group is share-alike: the Mecklenburg-Vorpommern lakes (`de-mv-*`, LUNG MV
depth areas) are CC BY-SA 3.0, and so are their derived archives; see
[docs/pipeline.md](docs/pipeline.md#germany-mecklenburg-vorpommern).
