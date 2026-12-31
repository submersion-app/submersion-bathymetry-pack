"""Write manifest.json for a release folder and stage its assets for upload.

Reads every build/<release>/ch-<lake>.pmtiles with its ch-<lake>-level.json
(and the waters of other publishers that build_at.py wrote, see below),
recomputes the water level with the current water_level.py unless the level
file already records that method, hard-links each archive as
build/<release>/upload/<id>-r<revision>.pmtiles, and writes
build/<release>/upload/manifest.json in the format of docs/format.md. With
build/<release>/outlines.geojson present (outlines.py), it is staged as
outlines-r<revision>.geojson and linked from the manifest.

Revisions are per file. The previously published manifest (--previous,
default <base-url>/manifest.json) is read: a water whose archive has the same
SHA-256 keeps its file name, so publish.py uploads nothing for it; a changed
archive gets the next revision of that water only; a new water starts at r1.
The app caches tiles by URL, so changed bytes must never reuse a name: the
next revision is one above the highest found in the previous manifest and
among the assets already in the GitHub release (--published), so a water
that was dropped and added again, or a file uploaded by an aborted publish,
never has its name reused. If the previous manifest cannot be read the run
stops; pass --previous none for a release that has no manifest yet.

    python pipeline/make_manifest.py --release v0 \\
        --base-url https://github.com/submersion-app/submersion-bathymetry-pack/releases/download/v0
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import urllib.error
import urllib.request
from urllib.parse import urlparse
from datetime import date
from pathlib import Path

from pmtiles.reader import MmapSource, Reader
from rasterio.crs import CRS
from rasterio.warp import transform_bounds

import catalogue
from fetch_swissalti3d import lake_bounds_lv95
from fetch_swisstopo import sha256_of
from water_level import water_level

# Level files written with this method are reused; others are recomputed.
LEVEL_METHOD = "swissalti3d-over-lake-mask-v2"

HERE = Path(__file__).resolve().parent

NAMES = {
    "aegerisee": "Ägerisee",
    "baldeggersee": "Baldeggersee",
    "bielersee": "Bielersee",
    "bodensee": "Bodensee",
    "brienzersee": "Brienzersee",
    "hallwilersee": "Hallwilersee",
    "lacdejoux": "Lac de Joux",
    "lacleman": "Lac Léman",
    "lacneuchatel": "Lac de Neuchâtel",
    "lagomaggiore": "Lago Maggiore",
    "lungernsee": "Lungerersee",
    "murtensee": "Murtensee",
    "rotsee": "Rotsee",
    "sarnersee": "Sarnersee",
    "sempachersee": "Sempachersee",
    "silsersee": "Silsersee",
    "silvaplanersee": "Silvaplanersee",
    "thunersee": "Thunersee",
    "vierwaldstaettersee": "Vierwaldstättersee",
    "walensee": "Walensee",
    "zuerichsee": "Zürichsee",
    "zugersee": "Zugersee",
}

SOURCES = [
    {
        "id": "swissbathy3d",
        "name": "swissBATHY3D",
        "attribution": "© swisstopo",
        "license": "Open Government Data (OGD), free use with attribution",
        "licenseUrl": "https://www.swisstopo.admin.ch/en/terms-of-use-free-geodata-and-geoservices",
        "url": "https://www.swisstopo.admin.ch/en/height-model-swissbathy3d",
    },
    {
        "id": "swissalti3d",
        "name": "swissALTI3D",
        "attribution": "© swisstopo",
        "license": "Open Government Data (OGD), free use with attribution",
        "licenseUrl": "https://www.swisstopo.admin.ch/en/terms-of-use-free-geodata-and-geoservices",
        "url": "https://www.swisstopo.admin.ch/en/height-model-swissalti3d",
    },
]


SOURCE_FIELDS = ("id", "name", "attribution", "license", "licenseUrl", "url")


def check_sources(sources: list[dict], waters: list[dict]) -> None:
    """Stop when a source cannot be credited completely: every one names the
    credit line, the licence, a link to the licence text and a link to the
    data set, and every water points at sources the manifest holds. Apps show
    these links (the credit line alone does not carry them)."""
    ids = {s["id"] for s in sources}
    problems = []
    for s in sources:
        for field in SOURCE_FIELDS:
            value = s.get(field)
            if not isinstance(value, str) or not value.strip():
                problems.append(f"source {s.get('id', '?')}: {field} missing")
        for field in ("licenseUrl", "url"):
            value = s.get(field)
            if isinstance(value, str) and value.strip():
                parsed = urlparse(value)
                if parsed.scheme != "https" or not parsed.hostname:
                    problems.append(f"source {s['id']}: {field} is not an https link with a host")
    for w in waters:
        if not isinstance(w.get("sourceId"), str) or w["sourceId"] not in ids:
            problems.append(f"water {w['id']}: sourceId {w.get('sourceId')!r} is not in the sources")
        if "shoreSourceId" in w and w["shoreSourceId"] not in ids:
            problems.append(f"water {w['id']}: shoreSourceId {w['shoreSourceId']!r} is not in the sources")
    if problems:
        raise SystemExit("incomplete credits:\n  " + "\n  ".join(problems))


COUNTRY = re.compile(r"[A-Z]{2}")


def with_countries(entry: dict, level: dict) -> dict:
    """The entry with every country a border water lies in, after `country`.

    For a water the catalogue holds, the catalogue decides, also when it
    lists no countries: a rebuild neither loses a list nor brings back one
    that was taken out. The level file's list is for a water that is not in
    the catalogue yet; one that differs from the catalogue's gets a warning.
    A water without a list lies in `country` only and gets no field. Stops on
    a code the app does not read: it would reject the whole manifest for it."""
    listed = catalogue.water_path(catalogue.ROOT, entry["id"])
    countries = level.get("countries")
    if listed.exists():
        built, countries = countries, json.loads(listed.read_text("utf-8")).get("countries")
        if built is not None and built != countries:
            print(f"WARNING {entry['id']}: the level file lists countries {built!r}, the catalogue {countries!r}; the catalogue's is used")

    def is_code(value) -> bool:
        return isinstance(value, str) and bool(COUNTRY.fullmatch(value))

    if not is_code(entry["country"]):
        raise SystemExit(f"{entry['id']}: country {entry['country']!r} is not two upper-case letters (ISO 3166-1 alpha-2)")
    if countries is None:
        return entry
    if (
        not isinstance(countries, list)
        or not countries
        or not all(is_code(code) for code in countries)
        or len(set(countries)) != len(countries)
    ):
        raise SystemExit(
            f"{entry['id']}: countries {countries!r} is not a list of different codes of two upper-case letters (ISO 3166-1 alpha-2)"
        )
    result = {}
    for key, value in entry.items():
        result[key] = value
        if key == "country":
            result["countries"] = countries
    return result


OUTLINES_KEY = "outlines"
GITHUB_RELEASE = re.compile(r"^https://github\.com/([^/]+/[^/]+)/releases/download/([^/]+)/?$")


def load_previous(source: str | None, base_url: str) -> dict | None:
    """The manifest the new one replaces: a path, a URL, or "none".

    Any failure stops the run: treating an unreadable manifest as "nothing
    published yet" would restage every file under -r1, a name an older
    build may already have used."""
    source = source or f"{base_url.rstrip('/')}/manifest.json"
    if source == "none":
        return None
    try:
        if not source.startswith(("http://", "https://")):
            return json.loads(Path(source).read_text("utf-8"))
        with urllib.request.urlopen(source, timeout=60) as r:
            return json.load(r)
    except (OSError, ValueError) as ex:  # URLError and HTTPError are OSErrors
        raise SystemExit(
            f"cannot read the previous manifest {source}: {ex}\n"
            "pass --previous none only for a release that has no manifest yet"
        )


def published_assets(spec: str | None, base_url: str) -> set[str]:
    """Names of the assets already in the release: spec is "owner/repo@tag",
    "none", or left out to derive it from a GitHub release --base-url."""
    if spec == "none":
        return set()
    if spec is None:
        m = GITHUB_RELEASE.match(base_url)
        if not m:
            raise SystemExit(
                "--published owner/repo@tag is needed when --base-url is not a GitHub release "
                "URL (or --published none if nothing is published)"
            )
        repo, tag = m[1], m[2]
    else:
        repo, _, tag = spec.partition("@")
        if not tag:
            raise SystemExit(f"--published {spec}: expected owner/repo@tag")
    try:
        out = subprocess.run(
            ["gh", "release", "view", tag, "--repo", repo, "--json", "assets"],
            check=True, capture_output=True, text=True,
        ).stdout
    except (OSError, subprocess.CalledProcessError) as ex:
        raise SystemExit(f"cannot list the assets of {repo}@{tag}: {ex}")
    return {a["name"] for a in json.loads(out)["assets"]}


class Stager:
    """Stages files under per-file revisions (see the module docstring)."""

    def __init__(
        self,
        upload: Path,
        base_url: str,
        previous: dict | None,
        published: set[str],
        routes: list[tuple[tuple[str, ...], str]] | None = None,
    ):
        self.upload, self.base_url = upload, base_url.rstrip("/")
        # (id prefixes, release URL): where a water's asset lives when not in the main release
        self.routes = routes or []
        self.published = published
        self.previous: dict[str, tuple[str, str]] = {}
        for w in (previous or {}).get("waters", []):
            self.previous[w["id"]] = (w["asset"]["url"].rsplit("/", 1)[-1], w["asset"]["sha256"])
        if previous and "outlines" in previous:
            o = previous["outlines"]
            self.previous[OUTLINES_KEY] = (o["url"].rsplit("/", 1)[-1], o["sha256"])
        self.staged: set[str] = set()
        self.counts = {"unchanged": 0, "changed": 0, "new": 0}

    def base_for(self, key: str) -> str:
        """Release URL that holds the asset of this water (the main one unless a route matches)."""
        for prefixes, url in self.routes:
            if key.startswith(prefixes):
                return url
        return self.base_url

    def stage(self, key: str, path: Path, stem: str, suffix: str) -> dict:
        sha = sha256_of(path)
        old = self.previous.get(key)
        if old and old[1] == sha:
            name, state = old[0], "unchanged"
        else:
            name = f"{stem}-r{self.highest_revision(stem, suffix, old) + 1}{suffix}"
            state = "changed" if old else "new"
        self.counts[state] += 1
        staged = self.upload / name
        if staged.exists():
            staged.unlink()
        os.link(path, staged)
        self.staged.add(name)
        return {"url": f"{self.base_for(key)}/{name}", "size": path.stat().st_size, "sha256": sha}

    def highest_revision(self, stem: str, suffix: str, old: tuple[str, str] | None) -> int:
        """Highest -r<n> of stem in the release or the previous manifest, 0 if none."""
        pattern = re.compile(rf"^{re.escape(stem)}-r(\d+){re.escape(suffix)}$")
        names = self.published | ({old[0]} if old else set())
        return max((int(m[1]) for n in names if (m := pattern.match(n))), default=0)

    def clean(self) -> None:
        """Drops files of earlier staging runs that this manifest does not list."""
        for f in [*self.upload.glob("*.pmtiles"), *self.upload.glob("*.geojson")]:
            if f.name not in self.staged:
                f.unlink()


def header_of(path: Path) -> dict:
    with path.open("rb") as f:
        return Reader(MmapSource(f)).header()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--release", required=True)
    parser.add_argument("--base-url", required=True)
    parser.add_argument(
        "--previous",
        help="published manifest to compare with: path, URL or 'none' (default: <base-url>/manifest.json)",
    )
    parser.add_argument(
        "--published",
        help="release whose asset names no new revision may reuse: owner/repo@tag or 'none' "
        "(default: derived from a GitHub release --base-url)",
    )
    parser.add_argument(
        "--extra-release",
        action="append",
        default=[],
        metavar="PREFIXES=URL",
        help="a GitHub release holds at most 1000 assets: waters whose id starts with one of the "
        "comma-separated PREFIXES (e.g. no-,gb-) are staged under this release URL instead of "
        "--base-url; the manifest lists their absolute asset URLs; repeatable",
    )
    parser.add_argument("--cache", type=Path, default=Path("cache"))
    args = parser.parse_args()
    routes = []
    for spec in args.extra_release:
        prefixes, sep, url = spec.partition("=")
        names = tuple(p.strip() for p in prefixes.split(","))
        if not sep or not all(names) or not GITHUB_RELEASE.match(url):
            raise SystemExit(
                f"--extra-release {spec}: expected PREFIXES=<GitHub release download URL>, "
                "with no empty prefix (an empty one matches every water)"
            )
        routes.append((names, url.rstrip("/")))

    folder = Path("build") / args.release
    upload = folder / "upload"
    upload.mkdir(exist_ok=True)
    previous = load_previous(args.previous, args.base_url)
    if previous is None:
        print("no previous manifest: every water starts at r1")
    published = published_assets(args.published, args.base_url)
    if args.published != "none":
        for _, url in routes:
            published |= published_assets(None, url)
    stager = Stager(upload, args.base_url, previous, published, routes)
    waters = []
    for pm in sorted(folder.glob("ch-*.pmtiles")):
        name = pm.stem  # ch-<lake>
        lake = name.removeprefix("ch-")
        level_file = folder / f"{name}-level.json"
        if not level_file.exists():
            print(f"{lake}: no level file, still building? skipped")
            continue
        info = json.loads(level_file.read_text())
        lake_zip = next(args.cache.glob(f"swissbathy3d_{lake}_*.zip"))
        shore = sorted((args.cache / "swissalti3d" / lake).glob("*.tif"))
        if info.get("method") == LEVEL_METHOD:
            level = {k: info[k] for k in ("waterLevelM", "bedTopM", "modeShare")}
        else:
            level = water_level(lake_zip, shore)
            info.update(level, method=LEVEL_METHOD)
            level_file.write_text(json.dumps(info, indent=2))
        if level["modeShare"] < 0.5:
            print(f"WARNING {lake}: weak water level peak {level}")

        h = header_of(pm)
        asset = stager.stage(name, pm, name, ".pmtiles")
        entry = {
            "id": name,
            "name": NAMES.get(lake, lake),
            "country": "CH",
            "sourceId": "swissbathy3d",
            "shoreSourceId": "swissalti3d",
            # The lake bed extent; the archive also holds a shore ring.
            "bbox": [
                round(v, 5)
                for v in transform_bounds(
                    CRS.from_epsg(2056), CRS.from_epsg(4326), *lake_bounds_lv95(lake_zip)
                )
            ],
            "waterLevelM": level["waterLevelM"],
            "sourceDatetime": info.get("sourceDatetime", ""),
            "minZoom": h["min_zoom"],
            "maxZoom": h["max_zoom"],
            "asset": asset,
        }
        waters.append(with_countries(entry, info))
        print(f"{lake}: {level['waterLevelM']} m, {pm.stat().st_size / 1e6:.1f} MB", flush=True)

    # Waters from other publishers (build_at.py): their level file carries
    # everything the manifest needs, including the publisher's water level.
    sources = list(SOURCES)
    extra = {"sources": []}
    for config in ("waters_at.json", "waters_donau.json", "waters_de_bb.json", "waters_fi.json", "waters_fr.json",
                   "waters_de_rp.json", "waters_de_mv.json", "waters_no.json", "waters_wales.json",
                   "waters_az.json"):
        extra["sources"] += json.loads((HERE / config).read_text("utf-8"))["sources"]
    for level_file in sorted(folder.glob("*-level.json")):
        info = json.loads(level_file.read_text("utf-8"))
        if info.get("method") != "published":
            continue
        pm = folder / f"{info['id']}.pmtiles"
        if not pm.exists():
            continue
        h = header_of(pm)
        asset = stager.stage(info["id"], pm, info["id"], ".pmtiles")
        entry = {
            k: info[k] for k in ("id", "name", "country", "sourceId", "bbox", "waterLevelM")
        }
        # Rivers (build_donau.py): heights relative to a flattened mean water
        # level, not absolute. Apps that only read depths can ignore it.
        if "elevationReference" in info:
            entry["elevationReference"] = info["elevationReference"]
        # Brandenburg (build_bb.py): shore terrain of another source, and a
        # lake bed interpolated from sparse soundings (see docs/format.md).
        for key in ("shoreSourceId", "bedSurvey"):
            if key in info:
                entry[key] = info[key]
        entry.update(
            sourceDatetime=info.get("sourceDatetime", ""),
            minZoom=h["min_zoom"],
            maxZoom=h["max_zoom"],
            asset=asset,
        )
        waters.append(with_countries(entry, info))
        for source_id in (info["sourceId"], info.get("shoreSourceId")):
            source = next((s for s in extra["sources"] if s["id"] == source_id), None)
            if source and source not in sources:
                sources.append(source)
        print(f"{info['id']}: {info['waterLevelM']} m (published), {pm.stat().st_size / 1e6:.1f} MB")

    manifest = {
        "schemaVersion": 0,
        "release": args.release,
        "generated": date.today().isoformat(),
        "prototype": True,
    }
    # Lake outlines (outlines.py), staged like the archives.
    outlines = folder / "outlines.geojson"
    if outlines.exists():
        listed = {w["id"] for w in waters}
        ids = {f["id"] for f in json.loads(outlines.read_text("utf-8"))["features"]}
        if listed - ids:
            raise SystemExit(f"outlines.geojson lacks {sorted(listed - ids)}; rerun outlines.py")
        manifest["outlines"] = stager.stage(OUTLINES_KEY, outlines, "outlines", ".geojson")
    check_sources(sources, waters)
    manifest["sources"] = sources
    manifest["waters"] = waters
    (upload / "manifest.json").write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    stager.clean()
    c = stager.counts
    print(f"{len(waters)} waters -> {upload / 'manifest.json'}")
    print(f"files: {c['unchanged']} unchanged (not uploaded again), {c['changed']} changed, {c['new']} new")


if __name__ == "__main__":
    main()
