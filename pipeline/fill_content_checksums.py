"""Fill in contentSha256 for lakes whose archive is already published.

The checksums GitHub reports are of the files, not of their content, so this
downloads each archive, checks it against the size and SHA-256 its catalogue
file states, computes the content checksum (archive.py) and writes it into
catalogue/waters/<id>.json. The archive is deleted again at once. It only
reads from GitHub.

A lake that has a content checksum is skipped unless it is named, so an
interrupted run continues where it stopped. The first run covered all 1,954
lakes (5.2 GB); after that the command that adds a lake writes the checksum
from the archive it has just built.

    python pipeline/fill_content_checksums.py                 # every lake without one
    python pipeline/fill_content_checksums.py ch-rotsee       # these lakes again
"""

from __future__ import annotations

import argparse
import sys
import tempfile
import urllib.request
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import catalogue
from archive import content_sha256, sha256_of

USER_AGENT = "submersion-bathymetry-pack"
CHUNK = 1 << 20


def download(url: str, target: Path) -> None:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=120) as response, target.open("wb") as out:
        while block := response.read(CHUNK):
            out.write(block)


def checksum_of(entry: dict, fetch: Callable[[str, Path], None], folder: Path, attempts: int) -> str:
    """Downloads one lake's archive and returns its content checksum."""
    asset = entry["asset"]
    target = folder / f"{entry['id']}.pmtiles"
    error: Exception | None = None
    for _ in range(attempts):
        try:
            fetch(asset["url"], target)
            error = None
            break
        except OSError as ex:  # URLError and timeouts are OSErrors
            error = ex
    try:
        if error is not None:
            raise ValueError(f"download failed: {error}")
        if target.stat().st_size != asset["size"]:
            raise ValueError(f"size is {target.stat().st_size}, the catalogue states {asset['size']}")
        actual = sha256_of(target)
        if actual != asset["sha256"]:
            raise ValueError(f"sha256 is {actual}, the catalogue states {asset['sha256']}")
        return content_sha256(target)
    finally:
        target.unlink(missing_ok=True)


def fill(
    root: Path,
    ids: list[str] | None = None,
    fetch: Callable[[str, Path], None] = download,
    jobs: int = 4,
    attempts: int = 3,
    report: Callable[[str], None] = lambda line: None,
) -> tuple[list[str], dict[str, str]]:
    """Writes contentSha256 into the catalogue files. Returns the ids done,
    in the order they finished, and the reason for each one that failed."""
    waters = catalogue.load(root).waters
    if ids:
        unknown = [i for i in ids if i not in waters]
        if unknown:
            raise catalogue.CatalogueError(f"not in the catalogue: {', '.join(unknown)}")
        todo = list(ids)
    else:
        todo = [key for key, entry in waters.items() if "contentSha256" not in entry]
    done: list[str] = []
    failed: dict[str, str] = {}
    with tempfile.TemporaryDirectory() as folder, ThreadPoolExecutor(max_workers=jobs) as pool:
        futures = {pool.submit(checksum_of, waters[key], fetch, Path(folder), attempts): key for key in todo}
        for future in as_completed(futures):
            key = futures[future]
            try:
                checksum = future.result()
            except (ValueError, OSError) as ex:  # a damaged archive raises either
                failed[key] = str(ex)
                report(f"{key}: FAILED, {ex}")
                continue
            entry = {k: v for k, v in waters[key].items() if k != "contentSha256"}
            entry["contentSha256"] = checksum
            catalogue.write_water(root, entry)
            done.append(key)
            report(f"{key}: {checksum} ({len(done) + len(failed)}/{len(todo)})")
    return done, failed


def run(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("ids", nargs="*", help="lakes to compute again (default: every lake without a checksum)")
    parser.add_argument("--catalogue", type=Path, default=catalogue.ROOT)
    parser.add_argument("--jobs", type=int, default=4, help="downloads at the same time")
    args = parser.parse_args(argv)
    try:
        done, failed = fill(args.catalogue, args.ids, jobs=args.jobs, report=lambda line: print(line, flush=True))
    except catalogue.CatalogueError as ex:
        print(ex)
        return 1
    print(f"{len(done)} content checksums written, {len(failed)} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(run())
