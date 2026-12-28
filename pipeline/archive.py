"""What makes a published archive reproducible: one fixed byte, one checksum.

Two things about a PMTiles archive are settled here.

The gzip byte. The pmtiles writer wraps the root directory, every leaf
directory and the metadata in gzip. A gzip header names the operating system
it was written on (byte 9 of the stream), and that byte follows the machine
and the Python version: 10 in every published archive, elsewhere for example
3 (Linux), 19 (macOS) or 255 (Python 3.14).
normalise_gzip_headers() sets it to 10 in a finished archive. With that, a
build gives the published file byte for byte on the machines compared so
far (Windows and Linux, Python 3.12, the pinned packages). The compressed
bytes after the header still come from the machine's deflate library; where
that is another one, the file differs and the content checksum does not.

The content checksum. content_sha256() is a SHA-256 over what an archive
holds and not over how it is wrapped, so two archives with the same content
have the same checksum even when their gzip bytes differ. It is made to
decide whether a lake needs a new revision. make_manifest.py does not use
it: it still compares the SHA-256 of the file. It covers, in this order:

1. the line "submersion-bathymetry-pack content 1";
2. the header fields that describe the content (tile type, tile compression,
   zoom range, bounds, centre), as JSON with sorted keys, on one line;
3. the metadata, as JSON with sorted keys, on one line;
4. every tile in ascending tile id: the id and the length, each as 8 bytes
   big-endian, then the tile's bytes. A tile stored once for several ids
   counts once per id.

It leaves out the offsets, lengths and counts in the header and the
directories themselves: they describe the layout, not the content.

    python pipeline/archive.py build/v0/ch-rotsee.pmtiles
        -> one JSON line per file: size, sha256, contentSha256, gzip bytes
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import mmap
import sys
import zlib
from collections.abc import Iterator
from contextlib import contextmanager
from enum import Enum
from pathlib import Path

from pmtiles.tile import Compression, MagicNumberNotFound, SpecVersionUnsupported, deserialize_directory, deserialize_header

# The operating-system byte of every gzip header in a published archive.
GZIP_OS_BYTE = 10
GZIP_OS_BYTE_INDEX = 9
GZIP_HEADER_LENGTH = 10
GZIP_MAGIC = b"\x1f\x8b\x08"  # two magic bytes, then "deflate"
GZIP_FLAGS_INDEX = 3
GZIP_FHCRC = 0x02  # the header is followed by a CRC of its own bytes

HEADER_LENGTH = 127
CONTENT_TAG = b"submersion-bathymetry-pack content 1\n"
# Header fields that describe what the archive holds; enum fields by number.
CONTENT_FIELDS = (
    "tile_type",
    "tile_compression",
    "min_zoom",
    "max_zoom",
    "min_lon_e7",
    "min_lat_e7",
    "max_lon_e7",
    "max_lat_e7",
    "center_zoom",
    "center_lon_e7",
    "center_lat_e7",
)
MAX_DIRECTORY_DEPTH = 4  # as the PMTiles reader allows
MAX_ZOOM = 31  # the last zoom level PMTiles has ids for
TILE_ID_END = (4 ** (MAX_ZOOM + 1) - 1) // 3  # one more than the last tile id
# What reading a damaged gzip stream or directory raises (BadGzipFile is an OSError).
DAMAGED = (OSError, EOFError, zlib.error, IndexError)


@contextmanager
def _mapped(path: Path) -> Iterator[mmap.mmap]:
    """The file as read-only memory, closed again on leaving (Windows cannot
    replace a file that is still mapped)."""
    with Path(path).open("rb") as f:
        try:
            mapping = mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ)
        except ValueError as ex:  # an empty file cannot be mapped
            raise ValueError(f"{path} is not a PMTiles archive: {ex}") from ex
        try:
            yield mapping
        finally:
            mapping.close()


def _header(mapping: mmap.mmap, path: Path) -> dict:
    try:
        return deserialize_header(mapping[:HEADER_LENGTH])
    except (MagicNumberNotFound, SpecVersionUnsupported, UnicodeDecodeError, ValueError, IndexError) as ex:
        raise ValueError(f"{path} is not a PMTiles version 3 archive") from ex


@contextmanager
def _archive(path: Path) -> Iterator[tuple[mmap.mmap, dict]]:
    """The mapped file and its header. Whatever reading its directories and
    gzip streams raises inside the block becomes one ValueError; a file that
    cannot be opened stays the OSError it is. Only archives with gzip
    directories are read: the pack publishes no other, and the pmtiles
    library unpacks no other."""
    with _mapped(path) as mapping:
        header = _header(mapping, path)
        if header["internal_compression"] != Compression.GZIP:
            raise ValueError(
                f"{path}: directories and metadata are not gzip ({header['internal_compression'].name}); "
                "the pack publishes gzip only"
            )
        try:
            yield mapping, header
        except DAMAGED as ex:
            raise ValueError(f"{path}: the archive is damaged: {ex!r}") from ex


def _directory(mapping: mmap.mmap, offset: int, length: int, depth: int) -> list:
    """The entries of one directory."""
    if depth >= MAX_DIRECTORY_DEPTH:
        raise ValueError("directories are nested deeper than PMTiles allows")
    return deserialize_directory(mapping[offset : offset + length])


def _directories(mapping: mmap.mmap, header: dict, offset: int, length: int, depth: int = 0) -> Iterator[tuple[int, list]]:
    """Every directory from the given one down: (file offset, entries)."""
    entries = _directory(mapping, offset, length, depth)
    yield offset, entries
    for entry in entries:
        if entry.run_length == 0:  # points at a leaf directory, not at a tile
            yield from _directories(
                mapping, header, header["leaf_directory_offset"] + entry.offset, entry.length, depth + 1
            )


def _tile_entries(mapping: mmap.mmap, header: dict, offset: int, length: int, depth: int = 0) -> Iterator:
    """The entries that name tiles, from the given directory down. A leaf
    directory is read where its pointer stands: a directory may list tiles
    next to pointers, and only then do the tile ids ascend."""
    for entry in _directory(mapping, offset, length, depth):
        if entry.run_length == 0:
            yield from _tile_entries(
                mapping, header, header["leaf_directory_offset"] + entry.offset, entry.length, depth + 1
            )
        else:
            yield entry


def gzip_stream_offsets(path: Path) -> list[int]:
    """File offsets of every gzip stream: root directory, metadata, leaves."""
    with _archive(path) as (mapping, header):
        offsets = [header["metadata_offset"]]
        offsets += [o for o, _ in _directories(mapping, header, header["root_offset"], header["root_length"])]
        for offset in offsets:
            if mapping[offset : offset + len(GZIP_MAGIC)] != GZIP_MAGIC:
                raise ValueError(f"{path}: no gzip stream at byte {offset}")
            if offset + GZIP_HEADER_LENGTH > len(mapping):
                raise ValueError(f"{path}: the file ends inside the gzip header at byte {offset}")
    return sorted(offsets)


def sections(path: Path) -> list[tuple[int, int, str]]:
    """(start, end, name) of the parts of an archive, in file order."""
    with _archive(path) as (_, header):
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


def gzip_os_bytes(path: Path) -> list[int]:
    """The operating-system byte of every gzip stream, in file order."""
    offsets = gzip_stream_offsets(path)
    with _mapped(path) as mapping:
        return [mapping[offset + GZIP_OS_BYTE_INDEX] for offset in offsets]


def normalise_gzip_headers(path: Path) -> int:
    """Sets the operating-system byte of every gzip header in the archive to
    GZIP_OS_BYTE, in place. Returns the number of gzip streams."""
    offsets = gzip_stream_offsets(path)
    with Path(path).open("r+b") as f:
        # All or nothing: look at every header before changing any.
        for offset in offsets:
            f.seek(offset + GZIP_FLAGS_INDEX)
            if f.read(1)[0] & GZIP_FHCRC:
                raise ValueError(
                    f"{path}: the gzip header at byte {offset} carries a header checksum, "
                    "which changing the operating-system byte would break"
                )
        for offset in offsets:
            f.seek(offset + GZIP_OS_BYTE_INDEX)
            f.write(bytes([GZIP_OS_BYTE]))
    return len(offsets)


def _canonical(value) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _fields(header: dict) -> dict:
    return {key: header[key].value if isinstance(header[key], Enum) else header[key] for key in CONTENT_FIELDS}


def _metadata(mapping: mmap.mmap, header: dict, path: Path):
    raw = gzip.decompress(mapping[header["metadata_offset"] : header["metadata_offset"] + header["metadata_length"]])
    try:
        return json.loads(raw)
    except ValueError as ex:
        raise ValueError(f"{path}: the metadata is not JSON: {ex}") from ex


def _tiles(mapping: mmap.mmap, header: dict, path: Path) -> Iterator[tuple[int, bytes]]:
    """Every tile as (tile id, bytes), in ascending tile id. A tile stored
    once for several ids comes once per id."""
    data = header["tile_data_offset"]
    stated = header["addressed_tiles_count"]  # 0 means the writer did not know
    seen = 0
    last = -1
    for entry in _tile_entries(mapping, header, header["root_offset"], header["root_length"]):
        # Both limits are checked before counting through the run length,
        # which in a damaged directory can be any number.
        if entry.tile_id + entry.run_length > TILE_ID_END:
            raise ValueError(f"{path}: tile {entry.tile_id} (run length {entry.run_length}) is beyond zoom {MAX_ZOOM}")
        seen += entry.run_length
        if stated and seen > stated:
            raise ValueError(f"{path}: the directory lists more tiles than the {stated} its header states")
        tile = mapping[data + entry.offset : data + entry.offset + entry.length]
        if len(tile) != entry.length:
            raise ValueError(f"{path}: tile {entry.tile_id} reaches past the end of the file")
        for tile_id in range(entry.tile_id, entry.tile_id + entry.run_length):
            if tile_id <= last:
                raise ValueError(f"{path}: tile ids are not ascending at {tile_id}")
            last = tile_id
            yield tile_id, tile


def header_fields(path: Path) -> dict:
    """The header fields the content checksum covers; enum fields by number."""
    with _archive(path) as (_, header):
        return _fields(header)


def metadata(path: Path):
    """The archive's metadata, as parsed JSON."""
    with _archive(path) as (mapping, header):
        return _metadata(mapping, header, path)


def tiles(path: Path) -> Iterator[tuple[int, bytes]]:
    """Every tile of the archive as (tile id, bytes), in ascending tile id."""
    with _archive(path) as (mapping, header):
        yield from _tiles(mapping, header, path)


def content_sha256(path: Path) -> str:
    """SHA-256 over the archive's content (see the module docstring).
    A file that is not a readable archive raises ValueError; a file that
    cannot be opened raises the OSError that says why."""
    digest = hashlib.sha256()
    digest.update(CONTENT_TAG)
    with _archive(path) as (mapping, header):
        digest.update(_canonical(_fields(header)) + b"\n")
        digest.update(_canonical(_metadata(mapping, header, path)) + b"\n")
        for tile_id, tile in _tiles(mapping, header, path):
            digest.update(tile_id.to_bytes(8, "big"))
            digest.update(len(tile).to_bytes(8, "big"))
            digest.update(tile)
    return digest.hexdigest()


def sha256_of(path: Path) -> str:
    """SHA-256 of the file as it is."""
    digest = hashlib.sha256()
    with Path(path).open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def run(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("archives", nargs="+", type=Path)
    args = parser.parse_args(argv)
    failed = False
    for path in args.archives:
        try:
            line = {
                "file": path.name,
                "size": path.stat().st_size,
                "sha256": sha256_of(path),
                "contentSha256": content_sha256(path),
                "gzipOsBytes": sorted(set(gzip_os_bytes(path))),
            }
        except (OSError, ValueError) as ex:
            message = str(ex)  # most of them name the file already
            print(message if str(path) in message else f"{path}: {message}", file=sys.stderr)
            failed = True
            continue
        print(json.dumps(line))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(run())
