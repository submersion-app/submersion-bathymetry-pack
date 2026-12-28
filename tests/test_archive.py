"""The archive writer's fixed gzip byte and the content checksum."""

from __future__ import annotations

import hashlib
import json

import pytest
from pmtiles.reader import MmapSource, Reader, all_tiles
from pmtiles.tile import Compression, tileid_to_zxy

import archive
from conftest import HEADER, METADATA, many_tiles, write_archive


def read_back(path):
    with path.open("rb") as f:
        source = MmapSource(f)
        return Reader(source).header(), Reader(source).metadata(), dict(all_tiles(source))


def set_os_bytes(path, value: int) -> None:
    offsets = archive.gzip_stream_offsets(path)
    with path.open("r+b") as f:
        for offset in offsets:
            f.seek(offset + 9)
            f.write(bytes([value]))


def expected_content_sha256(header: dict, metadata: dict, tiles: dict[int, bytes]) -> str:
    """The definition, written out a second time and independently of
    archive.py, so a change to either side fails the test."""
    # The writer takes the zoom range from the tiles, not from the header it is given.
    header = {**header, "min_zoom": tileid_to_zxy(min(tiles))[0], "max_zoom": tileid_to_zxy(max(tiles))[0]}
    fields = {
        "tile_type": header["tile_type"].value,
        "tile_compression": header["tile_compression"].value,
        **{
            key: header[key]
            for key in (
                "min_zoom", "max_zoom", "min_lon_e7", "min_lat_e7", "max_lon_e7", "max_lat_e7",
                "center_zoom", "center_lon_e7", "center_lat_e7",
            )
        },
    }

    def canonical(value) -> bytes:
        return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")

    digest = hashlib.sha256()
    digest.update(b"submersion-bathymetry-pack content 1\n")
    digest.update(canonical(fields) + b"\n")
    digest.update(canonical(metadata) + b"\n")
    for tile_id in sorted(tiles):
        digest.update(tile_id.to_bytes(8, "big"))
        digest.update(len(tiles[tile_id]).to_bytes(8, "big"))
        digest.update(tiles[tile_id])
    return digest.hexdigest()


class TestGzipByte:
    def test_small_archive_has_two_streams_set_to_10(self, tmp_path, small_tiles):
        path = write_archive(tmp_path / "a.pmtiles", small_tiles)
        assert archive.normalise_gzip_headers(path) == 2  # root directory, metadata
        assert archive.gzip_os_bytes(path) == [10, 10]

    def test_the_value_is_the_published_one(self):
        assert archive.GZIP_OS_BYTE == 10

    def test_leaf_directories_are_set_too(self, tmp_path):
        tiles = many_tiles()
        path = write_archive(tmp_path / "big.pmtiles", tiles)
        header, _, _ = read_back(path)
        assert header["leaf_directory_length"] > 0, "the fixture must force leaf directories"
        set_os_bytes(path, 255)
        streams = archive.normalise_gzip_headers(path)
        assert streams > 2
        assert archive.gzip_os_bytes(path) == [10] * streams

    def test_only_the_os_bytes_change(self, tmp_path):
        tiles = many_tiles(4000)
        path = write_archive(tmp_path / "a.pmtiles", tiles)
        set_os_bytes(path, 255)
        before = path.read_bytes()
        archive.normalise_gzip_headers(path)
        after = path.read_bytes()
        assert len(before) == len(after)
        changed = [i for i, (x, y) in enumerate(zip(before, after)) if x != y]
        assert changed == [offset + 9 for offset in archive.gzip_stream_offsets(path)]

    def test_the_archive_still_reads_the_same(self, tmp_path):
        tiles = many_tiles()
        path = write_archive(tmp_path / "big.pmtiles", tiles)
        archive.normalise_gzip_headers(path)
        header, metadata, read = read_back(path)
        assert metadata == METADATA
        assert header["addressed_tiles_count"] == len(tiles)
        assert read == {tileid_to_zxy(tile_id): data for tile_id, data in tiles.items()}

    def test_running_it_twice_changes_nothing(self, tmp_path, small_tiles):
        path = write_archive(tmp_path / "a.pmtiles", small_tiles)
        archive.normalise_gzip_headers(path)
        once = path.read_bytes()
        archive.normalise_gzip_headers(path)
        assert path.read_bytes() == once

    def test_a_stream_that_is_not_gzip_stops_the_run(self, tmp_path, small_tiles):
        path = write_archive(tmp_path / "a.pmtiles", small_tiles)
        offset = archive.gzip_stream_offsets(path)[1]  # the metadata
        with path.open("r+b") as f:
            f.seek(offset)
            f.write(b"\x00\x00")
        with pytest.raises(ValueError, match="gzip"):
            archive.normalise_gzip_headers(path)

    def test_a_file_that_is_no_archive_stops_the_run(self, tmp_path):
        path = tmp_path / "a.pmtiles"
        path.write_bytes(b"not an archive at all" * 20)
        with pytest.raises(ValueError, match="PMTiles"):
            archive.normalise_gzip_headers(path)


class TestContentChecksum:
    def test_it_follows_the_written_definition(self, tmp_path, small_tiles):
        path = write_archive(tmp_path / "a.pmtiles", small_tiles)
        assert archive.content_sha256(path) == expected_content_sha256(HEADER, METADATA, small_tiles)

    def test_a_known_archive_keeps_its_checksum(self, tmp_path, small_tiles):
        # A fixed value: the definition must not drift without someone noticing,
        # because the catalogue stores these checksums for every published lake.
        path = write_archive(tmp_path / "a.pmtiles", small_tiles)
        assert archive.content_sha256(path) == "8d31ac79473cbace5cd6104a627f341b807df3ea37b749280f2991705b6ecd84"

    def test_it_does_not_depend_on_the_gzip_wrapper(self, tmp_path):
        tiles = many_tiles(4000)
        path = write_archive(tmp_path / "a.pmtiles", tiles)
        checksums = set()
        for value in (255, 3, 10):
            set_os_bytes(path, value)
            checksums.add(archive.content_sha256(path))
        assert len(checksums) == 1

    def test_it_differs_from_the_file_checksum_only_in_what_it_covers(self, tmp_path, small_tiles):
        one = write_archive(tmp_path / "one.pmtiles", small_tiles)
        two = write_archive(tmp_path / "two.pmtiles", small_tiles)
        set_os_bytes(one, 255)
        set_os_bytes(two, 10)
        assert one.read_bytes() != two.read_bytes()
        assert archive.content_sha256(one) == archive.content_sha256(two)

    def test_leaf_directories_and_the_root_give_the_same_tiles(self, tmp_path):
        tiles = many_tiles()
        path = write_archive(tmp_path / "big.pmtiles", tiles)
        assert archive.content_sha256(path) == expected_content_sha256(HEADER, METADATA, tiles)

    def test_repeated_tiles_count_once_per_tile_id(self, tmp_path):
        # The writer stores equal neighbours once, with a run length.
        tiles = {7: b"same", 8: b"same", 9: b"same", 20: b"other", 21: b"same"}
        path = write_archive(tmp_path / "runs.pmtiles", tiles)
        header, _, _ = read_back(path)
        assert header["tile_entries_count"] < len(tiles)
        assert archive.content_sha256(path) == expected_content_sha256(HEADER, METADATA, tiles)

    @pytest.mark.parametrize(
        "change",
        [
            lambda tiles, metadata, header: tiles.__setitem__(6, b"six-siX"),
            lambda tiles, metadata, header: tiles.__setitem__(7, tiles.pop(6)),
            lambda tiles, metadata, header: tiles.pop(9),
            lambda tiles, metadata, header: metadata.__setitem__("attribution", "(c) other"),
            lambda tiles, metadata, header: header.__setitem__("max_lat_e7", header["max_lat_e7"] + 1),
            lambda tiles, metadata, header: header.__setitem__("tile_compression", Compression.GZIP),
        ],
        ids=["tile bytes", "tile id", "tile removed", "metadata", "bounds", "tile compression"],
    )
    def test_any_change_of_content_changes_it(self, tmp_path, small_tiles, change):
        base = archive.content_sha256(write_archive(tmp_path / "base.pmtiles", small_tiles))
        tiles, metadata, header = dict(small_tiles), dict(METADATA), dict(HEADER)
        change(tiles, metadata, header)
        changed = archive.content_sha256(write_archive(tmp_path / "changed.pmtiles", tiles, metadata, header))
        assert changed != base

    def test_the_order_of_metadata_keys_does_not_matter(self, tmp_path, small_tiles):
        one = write_archive(tmp_path / "one.pmtiles", small_tiles)
        two = write_archive(tmp_path / "two.pmtiles", small_tiles, dict(reversed(list(METADATA.items()))))
        assert one.read_bytes() != two.read_bytes()
        assert archive.content_sha256(one) == archive.content_sha256(two)


class TestDamagedArchives:
    def test_a_cut_off_directory_is_a_plain_error(self, tmp_path, small_tiles):
        import gzip

        path = write_archive(tmp_path / "a.pmtiles", small_tiles)
        offset = archive.gzip_stream_offsets(path)[0]
        header, _, _ = read_back(path)
        damaged = gzip.compress(b"\x05\x01")[: header["root_length"]].ljust(header["root_length"], b"\x00")
        with path.open("r+b") as f:
            f.seek(offset)
            f.write(damaged)
        for call in (archive.content_sha256, archive.gzip_stream_offsets, archive.normalise_gzip_headers):
            with pytest.raises(ValueError):
                call(path)

    def test_damaged_metadata_is_a_plain_error(self, tmp_path, small_tiles):
        path = write_archive(tmp_path / "a.pmtiles", small_tiles)
        offset = archive.gzip_stream_offsets(path)[1]
        with path.open("r+b") as f:
            f.seek(offset + 12)
            f.write(b"\xff\xff\xff\xff")
        with pytest.raises(ValueError):
            archive.content_sha256(path)


class TestBuildWriter:
    def test_build_water_writes_the_fixed_byte(self, tmp_path):
        import numpy as np

        import build_water
        from prototype import Level

        top = Level(10, 535, 358, np.zeros((256, 256), dtype="float32"))
        path = tmp_path / "ch-test.pmtiles"
        build_water.write(path, [(349525, b"tile")], {10: [1, 4]}, top, "ch-test", "(c) test")
        assert archive.gzip_os_bytes(path) == [10, 10]
        assert not path.with_name(path.name + ".tmp").exists()
        _, metadata, tiles = read_back(path)
        assert metadata["name"] == "ch-test"
        assert list(tiles.values()) == [b"tile"]
