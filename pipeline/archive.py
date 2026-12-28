"""What makes a published archive reproducible: one fixed byte, one checksum.

Two things about a PMTiles archive are settled here.

The gzip byte. The pmtiles writer wraps the root directory, every leaf
directory and the metadata in gzip. A gzip header names the operating system
it was written on (byte 9 of the stream), and that byte follows the machine
and the Python version: 10 in every published archive, 3 or 255 elsewhere.
normalise_gzip_headers() sets it to 10 in a finished archive, so the same
build gives the same file on any machine.

The content checksum. content_sha256() is a SHA-256 over what an archive
holds and not over how it is wrapped, so two archives with the same content
have the same checksum even when their gzip bytes differ. A lake gets a new
revision only when this checksum changes. It covers, in this order:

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
import zlib
from collections.abc import Iterator
from contextlib import contextmanager
from enum import Enum
from pathlib import Path

from pmtiles.tile import Compression, MagicNumberNotFound, SpecVersionUnsupported, deserialize_directory, deserialize_header

# The operating-system byte of every gzip header in a published archive.
GZIP_OS_BYTE = 10
GZIP_OS_BYTE_INDEX = 9
GZIP_MAGIC = b"\x1f\x8b\x08"  # two magic bytes, then "deflate"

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


def _directories(mapping: mmap.mmap, header: dict, offset: int, length: int, depth: int = 0) -> Iterator[tuple[int, list]]:
    """Every directory from the given one down: (file offset, entries)."""
    if depth >= MAX_DIRECTORY_DEPTH:
        raise ValueError("directories are nested deeper than PMTiles allows")
    entries = deserialize_directory(mapping[offset : offset + length])
    yield offset, entries
    for entry in entries:
        if entry.run_length == 0:  # points at a leaf directory, not at a tile
            yield from _directories(
                mapping, header, header["leaf_directory_offset"] + entry.offset, entry.length, depth + 1
            )


def gzip_stream_offsets(path: Path) -> list[int]:
    """File offsets of every gzip stream: root directory, metadata, leaves."""
    with _mapped(path) as mapping:
        header = _header(mapping, path)
        if header["internal_compression"] != Compression.GZIP:
            raise ValueError(
                f"{path}: directories and metadata are not gzip ({header['internal_compression'].name}); "
                "the pack publishes gzip only"
            )
        offsets = [header["metadata_offset"]]
        try:
            offsets += [o for o, _ in _directories(mapping, header, header["root_offset"], header["root_length"])]
        except DAMAGED as ex:
            raise ValueError(f"{path}: a directory cannot be read: {ex!r}") from ex
        for offset in offsets:
            if mapping[offset : offset + len(GZIP_MAGIC)] != GZIP_MAGIC:
                raise ValueError(f"{path}: no gzip stream at byte {offset}")
    return sorted(offsets)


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
        for offset in offsets:
            f.seek(offset + GZIP_OS_BYTE_INDEX)
            f.write(bytes([GZIP_OS_BYTE]))
    return len(offsets)


def _canonical(value) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def content_sha256(path: Path) -> str:
    """SHA-256 over the archive's content (see the module docstring).
    A file that cannot be read as an archive raises ValueError."""
    try:
        return _content_sha256(path)
    except DAMAGED as ex:
        raise ValueError(f"{path}: the archive is damaged: {ex!r}") from ex
    except json.JSONDecodeError as ex:
        raise ValueError(f"{path}: the metadata is not JSON: {ex}") from ex


def _content_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    digest.update(CONTENT_TAG)
    with _mapped(path) as mapping:
        header = _header(mapping, path)
        fields = {
            key: header[key].value if isinstance(header[key], Enum) else header[key] for key in CONTENT_FIELDS
        }
        digest.update(_canonical(fields) + b"\n")

        metadata = mapping[header["metadata_offset"] : header["metadata_offset"] + header["metadata_length"]]
        if header["internal_compression"] == Compression.GZIP:
            metadata = gzip.decompress(metadata)
        elif header["internal_compression"] != Compression.NONE:
            raise ValueError(f"{path}: cannot read {header['internal_compression'].name} metadata")
        digest.update(_canonical(json.loads(metadata)) + b"\n")

        data = header["tile_data_offset"]
        last = -1
        for _, entries in _directories(mapping, header, header["root_offset"], header["root_length"]):
            for entry in entries:
                if entry.run_length == 0:
                    continue
                tile = mapping[data + entry.offset : data + entry.offset + entry.length]
                if len(tile) != entry.length:
                    raise ValueError(f"{path}: tile {entry.tile_id} reaches past the end of the file")
                for tile_id in range(entry.tile_id, entry.tile_id + entry.run_length):
                    if tile_id <= last:
                        raise ValueError(f"{path}: tile ids are not ascending at {tile_id}")
                    last = tile_id
                    digest.update(tile_id.to_bytes(8, "big"))
                    digest.update(entry.length.to_bytes(8, "big"))
                    digest.update(tile)
    return digest.hexdigest()


def sha256_of(path: Path) -> str:
    """SHA-256 of the file as it is."""
    digest = hashlib.sha256()
    with Path(path).open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("archives", nargs="+", type=Path)
    args = parser.parse_args()
    for path in args.archives:
        print(
            json.dumps(
                {
                    "file": path.name,
                    "size": path.stat().st_size,
                    "sha256": sha256_of(path),
                    "contentSha256": content_sha256(path),
                    "gzipOsBytes": sorted(set(gzip_os_bytes(path))),
                }
            )
        )


if __name__ == "__main__":
    main()
