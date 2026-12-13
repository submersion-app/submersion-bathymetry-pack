# Prototype results

## Walensee (swissBATHY3D, 1 m, LV95/LN02)

Source: `swissbathy3d_walensee_2056_5728.esriasciigrid.zip`, 88.1 MB zipped,
46 grid files, 313.7 MB unzipped. Lake bed only (no shore terrain).

Pipeline: mosaic, bilinear reprojection to Web Mercator at z17 (256 px tiles,
about 0.8 m per pixel at 47 degrees north), NaN-aware 2x2 mean for z16..z10,
only tiles with data stored. Run with `pipeline/prototype.py`.

### Size per variant (whole lake, z10..z17)

| Tile size | Encoding | Archive | Tiles | Encode time |
|---|---|---|---|---|
| 256 | Terrarium WebP lossless (method 6) | **30.1 MB** | 907 | 1'839 s |
| 256 | UInt16 + Deflate (2 cm steps) | 41.3 MB | 907 | 11 s |
| 256 | Terrarium PNG | 45.8 MB | 907 | 48 s |
| 512 | Terrarium WebP lossless (method 6) | 29.9 MB | 274 | 860 s |
| 512 | UInt16 + Deflate (2 cm steps) | 42.4 MB | 274 | 13 s |
| 512 | Terrarium PNG | 45.7 MB | 274 | 50 s |

### Size per zoom level (256 px, Terrarium WebP)

| Zoom | Tiles | MB |
|---|---|---|
| 10-13 | 16 | 0.22 |
| 14 | 22 | 0.57 |
| 15 | 58 | 1.99 |
| 16 | 178 | 6.76 |
| 17 | 633 | 20.59 |

The overview of the whole lake (z10..z15) is about 2.8 MB; two thirds of the
archive is the finest level, which the app only loads where the camera is.

### Checks

- Terrarium WebP and PNG decode to identical elevations (lossless).
- UInt16 + Deflate differs by at most 1.2 cm (2 cm quantisation).

### Observations

- Terrarium WebP is the smallest by a clear margin; tile size (256 vs 512)
  barely changes the total.
- WebP method 6 is slow; the encode time only matters in CI. Lower methods
  still to be measured.
- Decode speed in the app (Flutter image codec vs. pure Dart) still to be
  measured.

## HTTP range requests on GitHub release assets

Asset: `walensee-256-terrarium-webp.pmtiles` on the prerelease
`proto-walensee-0`.

- `github.com/.../releases/download/...` answers `302` to
  `release-assets.githubusercontent.com`, which honours `Range` with
  `206 Partial Content` and `Accept-Ranges: bytes`.
- Latency per 60 KB range request: about 0.1-0.3 s through the redirect,
  about 0.09 s when the redirect target is reused.
- **No CORS headers** on either the redirect or the asset host. Native apps are
  unaffected; a browser (Flutter web build) cannot fetch the asset directly.
  The web build needs another host with CORS (for example GitHub Pages or a
  CDN) or a proxy. Open point.

## Production build (`build_water.py`)

| Water body | Content | Tiles | Archive | Build time |
|---|---|---|---|---|
| Walensee | lake bed | 907 | 30.4 MB | 3.6 min |
| Walensee | lake bed + 1 km shore (swissALTI3D 2 m) | 3,129 | 173 MB | 21 min |
| Walensee | same, elevations rounded to 1/16 m | 3,129 | **82 MB** | 12 min |
| Bodensee | lake bed (whole lake, unrounded) | 20,567 | 479 MB | 67 min |

- WebP method 4 instead of 6: 8 times faster, 1 % larger (30.4 vs 30.1 MB).
- Rounding to 1/16 m (6 cm, far below the vertical accuracy of either source)
  halves the archive: on a sample of z17 tiles 45 % of the exact size
  (1/8 m: 34 %, 1/4 m: 26 %).
- Of the 82 MB, 55 MB are z17. Land-only tiles do not need z17 (2 m source);
  dropping them is the next size win, but needs the app to draw a parent where
  a child is missing.
- Memory stays constant (block-wise); the in-memory prototype needed 11 GB for
  Bodensee and was stopped.
- Shore tiles: the ring is the lake's grid extent plus 1 km. Blocks of 16 x 16
  z17 tiles without any lake bed are skipped, so the ring is cut where it
  leaves the lake's blocks.

## Release v0 (all swissBATHY3D lakes, Wörthersee)

Built with `build_all.py` and `build_at.py`, z10..z17, shore ring 1 km
(swissALTI3D 2 m, Swiss lakes only), elevations rounded to 1/16 m.

| Water body | Country | Water level | Archive |
|---|---|---|---|
| Lac Léman | CH | 372.1 m | 331.5 MB |
| Bodensee | CH | 395.5 m | 282.4 MB |
| Vierwaldstättersee | CH | 433.6 m | 248.7 MB |
| Lac de Neuchâtel | CH | 429.3 m | 201.7 MB |
| Thunersee | CH | 557.7 m | 94.0 MB |
| Zürichsee | CH | 405.7 m | 94.0 MB |
| Brienzersee | CH | 563.7 m | 90.8 MB |
| Walensee | CH | 418.7 m | 89.7 MB |
| Lago Maggiore | CH | 193.4 m | 83.4 MB |
| Zugersee | CH | 413.7 m | 70.4 MB |
| Bielersee | CH | 429.2 m | 60.9 MB |
| Murtensee | CH | 429.3 m | 37.4 MB |
| Lac de Joux | CH | 1004.1 m | 37.2 MB |
| Sempachersee | CH | 503.8 m | 28.9 MB |
| Sarnersee | CH | 469.2 m | 28.7 MB |
| Ägerisee | CH | 724.1 m | 27.9 MB |
| Silvaplanersee | CH | 1790.7 m | 26.9 MB |
| Silsersee | CH | 1796.6 m | 26.2 MB |
| Hallwilersee | CH | 448.7 m | 25.0 MB |
| Lungerersee | CH | 688.0 m | 23.1 MB |
| Baldeggersee | CH | 463.2 m | 17.4 MB |
| Rotsee | CH | 419.4 m | 12.7 MB |
| Wörthersee | AT | 440.2 m | 7.2 MB |
| **Total** | | | **1.95 GB** |

- Largest archive: Lac Léman, well below the 2 GiB asset limit.
- Water levels checked against the published mean levels; all within a few
  decimetres. Murtensee has a weak peak (33 % of the samples) but the right
  level.
- `cache/` peaked at 4.9 GB (lake grids plus shore rings).
- Build time on a desktop PC: roughly half a day for all lakes, Neuchâtel
  alone 27 min.
