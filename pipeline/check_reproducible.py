"""Check that a rebuilt archive equals the published one byte for byte.

Compares the SHA-256 of a freshly built archive with the checksum of the
published file. When they differ and the published file is given (a path or
a URL), it says where: the differing bytes and the part of the archive each
lies in, or the parts whose sizes differ; whether the content differs or
only the wrapper; and which header fields, metadata entries and tiles
changed. CI runs this for the Rotsee on every pull request.

    python pipeline/check_reproducible.py build/ci/ch-rotsee.pmtiles \\
        --sha256 c84e5daf95b843494628d6c516f334c9676836a660f1875f703fa5bf45be0760 \\
        --published https://github.com/submersion-app/submersion-bathymetry-pack/releases/download/v0/ch-rotsee-r3.pmtiles
"""

from __future__ import annotations

import argparse
import http.client
import json
import mmap
import os
import re
import sys
import tempfile
import urllib.request
from bisect import bisect_right
from pathlib import Path

import archive
from archive import GZIP_OS_BYTE_INDEX, content_sha256, gzip_stream_offsets, sha256_of

USER_AGENT = "submersion-bathymetry-pack"
CHUNK = 1 << 20
SHA256 = re.compile(r"[0-9a-f]{64}")
# The first tile id of each zoom level: 0, 1, 5, 21, ...
ZOOM_STARTS = [(4**zoom - 1) // 3 for zoom in range(33)]


def _differing_offsets(one: Path, two: Path, limit: int) -> tuple[int, list[int]]:
    """How many bytes of two files of the same size differ, and the first
    `limit` offsets at which they do. Only those are kept: two large
    archives can differ in nearly every byte."""
    count, first = 0, []
    with one.open("rb") as f, two.open("rb") as g:
        with mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as a, mmap.mmap(g.fileno(), 0, access=mmap.ACCESS_READ) as b:
            for start in range(0, len(a), CHUNK):
                x, y = a[start : start + CHUNK], b[start : start + CHUNK]
                if x == y:
                    continue
                # A zero byte wherever the two blocks agree.
                mixed = (int.from_bytes(x, "big") ^ int.from_bytes(y, "big")).to_bytes(len(x), "big")
                count += len(x) - mixed.count(0)
                if len(first) < limit:
                    for index, byte in enumerate(mixed):
                        if byte:
                            first.append(start + index)
                            if len(first) == limit:
                                break
    return count, first


def _places(path: Path, offsets: list[int]) -> list[str] | None:
    """What each of these bytes is in the given archive, or None when its
    header cannot be read."""
    try:
        parts = archive.sections(path)
    except ValueError:
        return None
    try:
        os_bytes = {offset + GZIP_OS_BYTE_INDEX for offset in gzip_stream_offsets(path)}
    except ValueError:  # damaged directories: the parts are known all the same
        os_bytes = set()
    places = []
    for offset in offsets:
        name = next((f"in the {n}" for start, end, n in parts if start <= offset < end), "outside every part")
        places.append(name + (", the operating-system byte of a gzip header" if offset in os_bytes else ""))
    return places


def _byte_lines(built: Path, published: Path, offsets: list[int]) -> list[str]:
    """A line for each of these bytes. Archives of one size can still have
    their parts in different places, so a byte that is not the same thing in
    both is described for each."""
    ours, theirs = _places(built, offsets), _places(published, offsets)
    lines = []
    for i, offset in enumerate(offsets):
        if ours and theirs and ours[i] == theirs[i]:
            lines.append(f"  byte {offset}: {ours[i]}")
        else:
            sides = [f"{side} {places[i]}" for side, places in (("built", ours), ("published", theirs)) if places]
            lines.append(f"  byte {offset}: {', '.join(sides)}")
    return lines


def _part_sizes(built: Path, published: Path) -> list[str]:
    """The parts of the two archives that differ in length, and bytes that
    follow the last part."""
    try:
        ours, theirs = archive.sections(built), archive.sections(published)
    except ValueError:
        return []  # the content comparison below says what is wrong with the file
    sizes = [
        (name, end - start, their_end - their_start)
        for (start, end, name), (their_start, their_end, _) in zip(ours, theirs)
    ]
    # Below zero for a file that was cut off; the content comparison says so.
    rest = [max(0, path.stat().st_size - max(end for _, end, _ in parts)) for path, parts in ((built, ours), (published, theirs))]
    sizes.append(("after the last part", *rest))
    return [f"  {name}: built {one} bytes, published {two} bytes" for name, one, two in sizes if one != two]


def _json_text(value) -> str:
    """A value as the content checksum sees it: as JSON text, in which 256
    and 256.0 differ although they are equal in Python."""
    return json.dumps(value, sort_keys=True, ensure_ascii=False)


def _short(text: str) -> str:
    return text if len(text) <= 120 else text[:117] + "..."


def _short_pair(one: str, two: str) -> tuple[str, str]:
    """Two different texts, cut to a readable length in which they still
    differ: where they part only after the cut, their common start is left
    out up to shortly before that point."""
    if _short(one) != _short(two):
        return _short(one), _short(two)
    start = len(os.path.commonprefix([one, two])) - 40
    return "..." + _short(one[start:]), "..." + _short(two[start:])


def _content_details(built: Path, published: Path) -> list[str]:
    """Which header fields, metadata entries and tiles differ."""
    lines = []
    ours, theirs = archive.header_fields(built), archive.header_fields(published)
    lines += [
        f"  header field {key}: built {ours[key]}, published {theirs[key]}"
        for key in archive.CONTENT_FIELDS
        if ours[key] != theirs[key]
    ]

    ours, theirs = archive.metadata(built), archive.metadata(published)
    if _json_text(ours) != _json_text(theirs):
        lines.append("  the metadata differs:")
        if isinstance(ours, dict) and isinstance(theirs, dict):
            for key in sorted(set(ours) | set(theirs)):
                one, two = (_json_text(side[key]) if key in side else "(missing)" for side in (ours, theirs))
                if one != two:
                    one, two = _short_pair(one, two)
                    lines.append(f"    {key}: built {one}, published {two}")
        else:
            one, two = _short_pair(_json_text(ours), _json_text(theirs))
            lines.append(f"    built {one}, published {two}")

    # Both archives give their tiles in ascending tile id, so they are read side by side.
    equal = 0
    by_zoom: dict[int, list[int]] = {}  # zoom -> [changed, only built, only published]

    def note(tile_id: int, column: int) -> None:
        by_zoom.setdefault(bisect_right(ZOOM_STARTS, tile_id) - 1, [0, 0, 0])[column] += 1

    mine, others = archive.tiles(built), archive.tiles(published)
    one, two = next(mine, None), next(others, None)
    while one is not None or two is not None:
        if two is None or (one is not None and one[0] < two[0]):
            note(one[0], 1)
            one = next(mine, None)
        elif one is None or two[0] < one[0]:
            note(two[0], 2)
            two = next(others, None)
        else:
            if one[1] == two[1]:
                equal += 1
            else:
                note(one[0], 0)
            one, two = next(mine, None), next(others, None)
    if not by_zoom:
        lines.append(f"  the tiles are equal ({equal})")
    else:
        changed, only_built, only_published = (sum(counts[i] for counts in by_zoom.values()) for i in range(3))
        lines.append(
            f"  tiles: {equal} equal, {changed} changed, {only_built} only in the built archive, "
            f"{only_published} only in the published one"
        )
        for zoom, (changed, only_built, only_published) in sorted(by_zoom.items()):
            lines.append(
                f"    zoom {zoom}: {changed} changed, {only_built} only in the built archive, "
                f"{only_published} only in the published one"
            )
    return lines


def differences(built: Path, published: Path, limit: int = 20) -> list[str]:
    """What differs between the two files, as lines to print. Empty if nothing.

    For files of one size: the differing bytes and the part of the archive
    each lies in (in each archive, where that is not the same). For files
    of different sizes: the parts whose sizes differ. Either way: whether
    the content differs or only the wrapper, and if the content does, which
    header fields, metadata entries and tiles."""
    built_size, published_size = built.stat().st_size, published.stat().st_size
    if built_size != published_size:
        lines = [f"size: built {built_size} bytes, published {published_size} bytes", *_part_sizes(built, published)]
    else:
        count, first = _differing_offsets(built, published, limit)
        if not count:
            return []
        lines = [f"{count} bytes differ of {built_size}", *_byte_lines(built, published, first)]
        if count > len(first):
            lines.append(f"  and {count - len(first)} more")
    try:
        same = content_sha256(built) == content_sha256(published)
        details = [] if same else _content_details(built, published)
    except ValueError as ex:
        lines.append(f"the content checksums could not be compared: {ex}")
    else:
        lines.append(
            "the content checksums are equal: tiles, header fields and metadata match, only the wrapper differs"
            if same
            else "the content checksums differ: tiles, header fields or metadata changed"
        )
        lines += details
    return lines


def _fetch(source: str, folder: Path) -> Path:
    """The published file: a local path as it is, a URL downloaded into folder."""
    if not source.startswith(("http://", "https://")):
        return Path(source)
    target = folder / source.rsplit("/", 1)[-1]
    request = urllib.request.Request(source, headers={"User-Agent": USER_AGENT})
    received = 0
    with urllib.request.urlopen(request, timeout=120) as response, target.open("wb") as out:
        expected = response.headers.get("Content-Length")
        while block := response.read(CHUNK):
            out.write(block)
            received += len(block)
    # A connection that closes early ends the loop without an error.
    if expected is not None and received != int(expected):
        raise OSError(f"the download ended after {received} of {expected} bytes")
    return target


def _sha256_argument(text: str) -> str:
    value = text.strip().lower()
    if not SHA256.fullmatch(value):
        raise argparse.ArgumentTypeError("a SHA-256 is 64 hex digits")
    return value


def _showable(text: str) -> str:
    """The text with every character escaped that the output cannot hold.
    Output sent to a file or a pipe on Windows is not UTF-8 by default."""
    encoding = sys.stdout.encoding or "utf-8"
    return text.encode(encoding, "backslashreplace").decode(encoding)


def run(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("built", type=Path, help="the archive just built")
    parser.add_argument("--sha256", required=True, type=_sha256_argument, help="SHA-256 of the published archive")
    parser.add_argument("--published", help="path or URL of the published archive, read only to explain a difference")
    args = parser.parse_args(argv)

    if not args.built.is_file():
        print(f"{args.built} does not exist: the build did not produce this archive")
        return 1
    actual = sha256_of(args.built)
    if actual == args.sha256:
        print(f"{args.built.name}: equals the published archive byte for byte (sha256 {actual})")
        return 0
    print(f"{args.built.name}: sha256 {actual}, the published archive has {args.sha256}")
    if args.published:
        with tempfile.TemporaryDirectory() as folder:
            try:
                published = _fetch(args.published, Path(folder))
                if sha256_of(published) != args.sha256:
                    text = f"{args.published} does not have the expected checksum either; nothing to compare with"
                else:
                    text = "\n".join(differences(args.built, published))
            except (OSError, ValueError, http.client.HTTPException) as ex:
                # A download fails with an OSError or, when the answer is no proper HTTP, an HTTPException.
                text = f"the published archive {args.published} could not be read, so the difference is not explained: {ex}"
        # Outside the try: a failure to print must not be blamed on the archive.
        print(_showable(text))
    return 1


if __name__ == "__main__":
    sys.exit(run())
