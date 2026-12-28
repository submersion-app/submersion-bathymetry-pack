"""The archive writer's fixed gzip byte and the content checksum."""

from __future__ import annotations

import gzip
import hashlib
import json

import pytest
from pmtiles.reader import MmapSource, Reader, all_tiles
from pmtiles.tile import (
    Compression,
    Entry,
    deserialize_directory,
    deserialize_header,
    serialize_directory,
    serialize_header,
    tileid_to_zxy,
)

import archive
from conftest import HEADER, METADATA, many_tiles, write_archive


def read_back(path):
    with path.open("rb") as f:
        source = MmapSource(f)
        return Reader(source).header(), Reader(source).metadata(), dict(all_tiles(source))


def stream_offsets(path) -> list[int]:
    """Where the gzip streams start, worked out here from the header and the
    root directory with the pmtiles library alone, so the tests do not ask
    archive.py where to look for what archive.py has to find."""
    data = path.read_bytes()
    header = deserialize_header(data[:127])
    root = data[header["root_offset"] : header["root_offset"] + header["root_length"]]
    leaves = [header["leaf_directory_offset"] + e.offset for e in deserialize_directory(root) if e.run_length == 0]
    return sorted([header["root_offset"], header["metadata_offset"], *leaves])


def os_bytes(path) -> list[int]:
    data = path.read_bytes()
    return [data[offset + 9] for offset in stream_offsets(path)]


def set_os_bytes(path, value: int) -> None:
    offsets = stream_offsets(path)
    with path.open("r+b") as f:
        for offset in offsets:
            f.seek(offset + 9)
            f.write(bytes([value]))


def with_directory(path, directory: bytes, metadata: bytes, compression=Compression.GZIP, leaves=b"", **fields):
    """Rewrites an archive with another root directory, metadata and leaf
    directories, given as they are to stand in the file; fields change the
    header."""
    raw = path.read_bytes()
    header = deserialize_header(raw[:127])
    tile_data = raw[header["tile_data_offset"] :]
    metadata_offset = 127 + len(directory)
    leaf_offset = metadata_offset + len(metadata)
    header.update(
        internal_compression=compression,
        root_length=len(directory),
        metadata_offset=metadata_offset,
        metadata_length=len(metadata),
        leaf_directory_offset=leaf_offset,
        leaf_directory_length=len(leaves),
        tile_data_offset=leaf_offset + len(leaves),
        **fields,
    )
    path.write_bytes(serialize_header(header) + directory + metadata + leaves + tile_data)
    return path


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
        leaves = len(stream_offsets(path)) - 2
        assert leaves > 1, "more than one leaf, so a walk that stops after the first is caught"
        set_os_bytes(path, 255)
        assert os_bytes(path) == [255] * (leaves + 2)
        assert archive.normalise_gzip_headers(path) == leaves + 2
        assert os_bytes(path) == [10] * (leaves + 2)
        assert archive.gzip_os_bytes(path) == [10] * (leaves + 2)

    def test_every_gzip_stream_is_found(self, tmp_path, small_tiles):
        for name, tiles in (("small.pmtiles", small_tiles), ("big.pmtiles", many_tiles())):
            path = write_archive(tmp_path / name, tiles)
            assert archive.gzip_stream_offsets(path) == stream_offsets(path)

    def test_only_the_os_bytes_change(self, tmp_path):
        tiles = many_tiles(4000)
        path = write_archive(tmp_path / "a.pmtiles", tiles)
        set_os_bytes(path, 255)
        before = path.read_bytes()
        archive.normalise_gzip_headers(path)
        after = path.read_bytes()
        assert len(before) == len(after)
        changed = [i for i, (x, y) in enumerate(zip(before, after)) if x != y]
        assert changed == [offset + 9 for offset in stream_offsets(path)]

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

    def test_a_header_cut_off_by_the_end_of_the_file_stops_the_run(self, tmp_path, small_tiles):
        path = write_archive(tmp_path / "a.pmtiles", small_tiles)
        metadata = stream_offsets(path)[1]
        cut = path.read_bytes()[: metadata + 5]  # the gzip magic is there, byte 9 is not
        path.write_bytes(cut)
        for call in (archive.gzip_stream_offsets, archive.gzip_os_bytes, archive.normalise_gzip_headers):
            with pytest.raises(ValueError, match="ends inside"):
                call(path)
        assert path.read_bytes() == cut, "nothing was written past the end"

    def test_a_header_with_a_checksum_of_its_own_is_left_alone(self, tmp_path, small_tiles):
        # Byte 3 holds the flags; FHCRC (2) says a CRC of the header follows it.
        path = write_archive(tmp_path / "a.pmtiles", small_tiles)
        set_os_bytes(path, 255)
        with path.open("r+b") as f:
            f.seek(stream_offsets(path)[1] + 3)
            f.write(b"\x02")
        before = path.read_bytes()
        with pytest.raises(ValueError, match="header checksum"):
            archive.normalise_gzip_headers(path)
        assert path.read_bytes() == before, "no stream is changed when one cannot be"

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


class TestContentParts:
    def test_the_parts_the_checksum_covers_can_be_read_one_by_one(self, tmp_path):
        tiles = {7: b"same", 8: b"same", 9: b"same", 20: b"other"}
        path = write_archive(tmp_path / "a.pmtiles", tiles)
        fields = archive.header_fields(path)
        assert fields["max_lat_e7"] == HEADER["max_lat_e7"] and fields["tile_type"] == HEADER["tile_type"].value
        assert set(fields) == set(archive.CONTENT_FIELDS)
        assert archive.metadata(path) == METADATA
        assert list(archive.tiles(path)) == sorted(tiles.items())

    def test_tiles_come_from_leaf_directories_too(self, tmp_path):
        tiles = many_tiles()
        path = write_archive(tmp_path / "big.pmtiles", tiles)
        assert dict(archive.tiles(path)) == tiles


class TestMixedDirectories:
    """A directory may list tiles next to pointers to leaf directories. The
    pmtiles writer never does that, but another tool may."""

    METADATA_BYTES = gzip.compress(json.dumps(METADATA).encode("utf-8"), mtime=0)
    FIVE, SIX, NINE = Entry(5, 0, 4, 1), Entry(6, 4, 7, 1), Entry(9, 11, 4, 1)  # as the writer stores small_tiles

    def mixed(self, path, before, in_leaf, after):
        leaf = serialize_directory(in_leaf)
        root = serialize_directory([*before, Entry(in_leaf[0].tile_id, 0, len(leaf), 0), *after])
        return with_directory(path, root, self.METADATA_BYTES, leaves=leaf)

    @pytest.mark.parametrize(
        "before, in_leaf, after",
        [([], [FIVE, SIX], [NINE]), ([FIVE], [SIX], [NINE]), ([FIVE], [SIX, NINE], [])],
        ids=["leaf first", "leaf between", "leaf last"],
    )
    def test_the_layout_changes_neither_the_tiles_nor_the_checksum(self, tmp_path, small_tiles, before, in_leaf, after):
        path = write_archive(tmp_path / "a.pmtiles", small_tiles)
        checksum = archive.content_sha256(path)
        self.mixed(path, before, in_leaf, after)
        assert list(archive.tiles(path)) == sorted(small_tiles.items())
        assert archive.content_sha256(path) == checksum
        assert archive.gzip_stream_offsets(path) == stream_offsets(path)
        assert len(stream_offsets(path)) == 3

    def test_a_leaf_that_reaches_past_the_next_entry_is_refused(self, tmp_path, small_tiles):
        path = write_archive(tmp_path / "a.pmtiles", small_tiles)
        self.mixed(path, [], [self.FIVE, self.NINE], [self.SIX])
        with pytest.raises(ValueError, match="not ascending at 6"):
            archive.content_sha256(path)


class TestMissingFile:
    def test_a_file_that_is_not_there_is_not_called_damaged(self, tmp_path):
        for call in (archive.content_sha256, archive.gzip_stream_offsets, archive.header_fields, archive.metadata):
            with pytest.raises(FileNotFoundError):
                call(tmp_path / "nothing.pmtiles")
        with pytest.raises(FileNotFoundError):
            list(archive.tiles(tmp_path / "nothing.pmtiles"))


class TestCommand:
    def test_it_prints_one_line_per_archive(self, tmp_path, small_tiles, capsys):
        path = write_archive(tmp_path / "a.pmtiles", small_tiles)
        assert archive.run([str(path)]) == 0
        line = json.loads(capsys.readouterr().out)
        assert line["file"] == "a.pmtiles" and line["contentSha256"] == archive.content_sha256(path)

    def test_a_bad_file_is_named_and_the_others_still_print(self, tmp_path, small_tiles, capsys):
        good = write_archive(tmp_path / "good.pmtiles", small_tiles)
        bad = tmp_path / "bad.pmtiles"
        bad.write_bytes(b"not an archive at all" * 20)
        assert archive.run([str(bad), str(tmp_path / "missing.pmtiles"), str(good)]) == 1
        captured = capsys.readouterr()
        assert json.loads(captured.out)["file"] == "good.pmtiles"
        assert [line.count(".pmtiles") for line in captured.err.splitlines()] == [1, 1], "each file is named once"
        assert "bad.pmtiles" in captured.err and "missing.pmtiles" in captured.err

    def test_an_error_that_does_not_name_the_file_gets_its_name(self, tmp_path, small_tiles, capsys, monkeypatch):
        path = write_archive(tmp_path / "a.pmtiles", small_tiles)

        def refuse(_):
            raise ValueError("directories are nested deeper than PMTiles allows")

        monkeypatch.setattr(archive, "content_sha256", refuse)
        assert archive.run([str(path)]) == 1
        assert capsys.readouterr().err == f"{path}: directories are nested deeper than PMTiles allows\n"


class TestDamagedArchives:
    METADATA_BYTES = gzip.compress(json.dumps(METADATA).encode("utf-8"), mtime=0)

    def test_an_archive_without_compression_is_refused_but_not_called_damaged(self, tmp_path, small_tiles):
        # Valid PMTiles, but the library reads gzip directories only.
        path = write_archive(tmp_path / "a.pmtiles", small_tiles)
        raw = path.read_bytes()
        header = deserialize_header(raw[:127])
        root = gzip.decompress(raw[127 : 127 + header["root_length"]])
        with_directory(path, root, json.dumps(METADATA).encode("utf-8"), Compression.NONE)
        for call in (archive.content_sha256, archive.metadata, archive.gzip_stream_offsets):
            with pytest.raises(ValueError, match="not gzip") as error:
                call(path)
            assert "damaged" not in str(error.value)

    def test_more_tiles_than_the_header_states_stop_the_run(self, tmp_path, small_tiles):
        # Without a limit, this run length would keep the loop going for days.
        path = write_archive(tmp_path / "a.pmtiles", small_tiles)
        with_directory(path, serialize_directory([Entry(5, 0, 4, 2**40)]), self.METADATA_BYTES)
        with pytest.raises(ValueError, match="more tiles than the 3 its header states"):
            archive.content_sha256(path)

    @pytest.mark.parametrize("entry", [Entry(2**64, 0, 4, 1), Entry(5, 0, 4, 2**64)], ids=["tile id", "run length"])
    def test_a_tile_id_beyond_the_last_zoom_stops_the_run(self, tmp_path, small_tiles, entry):
        path = write_archive(tmp_path / "a.pmtiles", small_tiles)
        # A header may leave the count at 0, for unknown; then only the ids are a limit.
        with_directory(path, serialize_directory([entry]), self.METADATA_BYTES, addressed_tiles_count=0)
        with pytest.raises(ValueError, match="beyond zoom 31"):
            archive.content_sha256(path)

    def test_a_header_without_a_tile_count_is_accepted(self, tmp_path, small_tiles):
        path = write_archive(tmp_path / "a.pmtiles", small_tiles)
        before = archive.content_sha256(path)
        root = path.read_bytes()[127 : 127 + deserialize_header(path.read_bytes()[:127])["root_length"]]
        with_directory(path, root, self.METADATA_BYTES, addressed_tiles_count=0)
        assert archive.content_sha256(path) == before

    def test_a_cut_off_directory_is_a_plain_error(self, tmp_path, small_tiles):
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

    def test_nothing_is_left_behind_when_the_byte_cannot_be_set(self, tmp_path, monkeypatch):
        import numpy as np

        import build_water
        from prototype import Level

        def refuse(path):
            raise ValueError("not gzip")

        monkeypatch.setattr(build_water, "normalise_gzip_headers", refuse)
        top = Level(10, 535, 358, np.zeros((256, 256), dtype="float32"))
        path = tmp_path / "ch-test.pmtiles"
        with pytest.raises(ValueError, match="not gzip"):
            build_water.write(path, [(349525, b"tile")], {10: [1, 4]}, top, "ch-test", "(c) test")
        assert list(tmp_path.iterdir()) == []

    @pytest.mark.parametrize("stop", [OSError("No space left on device"), KeyboardInterrupt()], ids=["disk full", "Ctrl-C"])
    def test_a_build_that_stops_while_writing_keeps_the_old_archive_only(self, tmp_path, monkeypatch, stop):
        import numpy as np

        import build_water
        from prototype import Level

        def fail(self, header, metadata):
            self.f.write(b"half an archive")
            raise stop

        monkeypatch.setattr(build_water.Writer, "finalize", fail)
        top = Level(10, 535, 358, np.zeros((256, 256), dtype="float32"))
        path = tmp_path / "ch-test.pmtiles"
        path.write_bytes(b"the archive built before")
        with pytest.raises(type(stop)):
            build_water.write(path, [(349525, b"tile")], {10: [1, 4]}, top, "ch-test", "(c) test")
        assert [p.name for p in tmp_path.iterdir()] == ["ch-test.pmtiles"]
        assert path.read_bytes() == b"the archive built before"
