# The catalogue

This folder is the source of truth for what the lake pack holds. A release's
`manifest.json` and `outlines.geojson` are assembled from it and from nothing
else; neither is committed.

| File | Holds |
| --- | --- |
| `sources.json` | Every source, as the manifest lists it: credit line, licence, link to the licence text, link to the data set. |
| `waters/<id>.json` | One lake: its manifest entry, plus `contentSha256` (a checksum of the archive's content, see `pipeline/archive.py`) and, for lakes built in CI, `build`. |
| `outlines/<id>.geojson` | That lake's outline: one GeoJSON `Feature` on one line. |

One file per lake keeps a change to one lake a small diff and lets two pull
requests add different lakes without a conflict.

The first content is the manifest of release `v0` and `outlines-r7.geojson`,
split by `pipeline/split_manifest.py` on 2026-12-28. Read back, the catalogue
gives that manifest again byte for byte.

```sh
python pipeline/check_catalogue.py              # the rules every change must pass
python pipeline/check_catalogue.py --network    # also: is every archive published as stated?
python pipeline/assemble.py --release 2026.12.28 --out build/release
```

`manifest.json` is described by [docs/manifest.schema.json](../docs/manifest.schema.json).
An archive's bytes never change under a name: a changed archive gets the
next revision (`<id>-r<n>.pmtiles`) in a new archive store, and the lake's
file is updated to name it. `contentSha256` belongs to the archive too, and
the checker cannot see that it is an old one, so compute it again once the
archive is published:

```sh
python pipeline/fill_content_checksums.py <id>
```
