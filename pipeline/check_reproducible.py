"""Check that a rebuilt archive equals the published one byte for byte.

Compares the SHA-256 of a freshly built archive with the checksum of the
published file. When they differ and the published file is given (a path or
a URL), it says where: how many bytes, which part of the archive each lies
in, and whether the content differs or only the wrapper. CI runs this for
the Rotsee on every pull request.

    python pipeline/check_reproducible.py build/ci/ch-rotsee.pmtiles \\
        --sha256 c84e5daf95b843494628d6c516f334c9676836a660f1875f703fa5bf45be0760 \\
        --published https://github.com/submersion-app/submersion-bathymetry-pack/releases/download/v0/ch-rotsee-r3.pmtiles
"""

from __future__ import annotations

import argparse
import mmap
import sys
import tempfile
import urllib.request
from pathlib import Path

from pmtiles.tile import deserialize_header

from archive import GZIP_OS_BYTE_INDEX, HEADER_LENGTH, content_sha256, gzip_stream_offsets, sha256_of

USER_AGENT = "submersion-bathymetry-pack"
CHUNK = 1 << 20


def _differing_offsets(one: Path, two: Path) -> list[int]:
    """Offsets at which two files of the same size differ."""
    offsets: list[int] = []
    with one.open("rb") as f, two.open("rb") as g:
        with mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as a, mmap.mmap(g.fileno(), 0, access=mmap.ACCESS_READ) as b:
            for start in range(0, len(a), CHUNK):
                x, y = a[start : start + CHUNK], b[start : start + CHUNK]
                if x != y:
                    offsets += [start + i for i in range(len(x)) if x[i] != y[i]]
    return offsets


def _sections(path: Path) -> list[tuple[int, int, str]]:
    """(start, end, name) of the parts of an archive, in file order."""
    with path.open("rb") as f:
        header = deserialize_header(f.read(HEADER_LENGTH))
    parts = [(0, HEADER_LENGTH, "header")]
    for key, name in (
        ("root", "root directory"),
        ("metadata", "metadata"),
        ("leaf_directory", "leaf directories"),
        ("tile_data", "tile data"),
    ):
        start = header[f"{key}_offset"]
        parts.append((start, start + header[f"{key}_length"], name))
    return parts


def differences(built: Path, published: Path, limit: int = 20) -> list[str]:
    """What differs between the two files, as lines to print. Empty if nothing."""
    built_size, published_size = built.stat().st_size, published.stat().st_size
    if built_size != published_size:
        lines = [f"size: built {built_size} bytes, published {published_size} bytes"]
    else:
        offsets = _differing_offsets(built, published)
        if not offsets:
            return []
        sections = _sections(published)
        os_bytes = {offset + GZIP_OS_BYTE_INDEX for offset in gzip_stream_offsets(published)}
        lines = [f"{len(offsets)} bytes differ of {built_size}"]
        for offset in offsets[:limit]:
            name = next((n for start, end, n in sections if start <= offset < end), "outside every part")
            note = ", the operating-system byte of a gzip header" if offset in os_bytes else ""
            lines.append(f"  byte {offset}: in the {name}{note}")
        if len(offsets) > limit:
            lines.append(f"  and {len(offsets) - limit} more")
    try:
        same = content_sha256(built) == content_sha256(published)
    except ValueError as ex:
        lines.append(f"the content checksums could not be compared: {ex}")
    else:
        lines.append(
            "the content checksums are equal: tiles, header fields and metadata match, only the wrapper differs"
            if same
            else "the content checksums differ: tiles, header fields or metadata changed"
        )
    return lines


def _fetch(source: str, folder: Path) -> Path:
    """The published file: a local path as it is, a URL downloaded into folder."""
    if not source.startswith(("http://", "https://")):
        return Path(source)
    target = folder / source.rsplit("/", 1)[-1]
    request = urllib.request.Request(source, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=120) as response, target.open("wb") as out:
        while block := response.read(CHUNK):
            out.write(block)
    return target


def run(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("built", type=Path, help="the archive just built")
    parser.add_argument("--sha256", required=True, help="SHA-256 of the published archive")
    parser.add_argument("--published", help="path or URL of the published archive, read only to explain a difference")
    args = parser.parse_args(argv)

    actual = sha256_of(args.built)
    if actual == args.sha256:
        print(f"{args.built.name}: equals the published archive byte for byte (sha256 {actual})")
        return 0
    print(f"{args.built.name}: sha256 {actual}, the published archive has {args.sha256}")
    if args.published:
        with tempfile.TemporaryDirectory() as folder:
            published = _fetch(args.published, Path(folder))
            if sha256_of(published) != args.sha256:
                print(f"{args.published} does not have the expected checksum either; nothing to compare with")
            else:
                print("\n".join(differences(args.built, published)))
    return 1


if __name__ == "__main__":
    sys.exit(run())
