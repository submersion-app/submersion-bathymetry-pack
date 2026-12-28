"""Comparing a rebuilt archive with the published one."""

from __future__ import annotations

import http.client
import io

import pytest

import archive
import check_reproducible
from conftest import HEADER, METADATA, many_tiles, write_archive


def built_and_published(tmp_path, tiles):
    built = write_archive(tmp_path / "built.pmtiles", tiles)
    archive.normalise_gzip_headers(built)
    published = tmp_path / "published.pmtiles"
    published.write_bytes(built.read_bytes())
    return built, published


def flip(path, offset: int) -> None:
    with path.open("r+b") as f:
        f.seek(offset)
        byte = f.read(1)[0]
        f.seek(offset)
        f.write(bytes([byte ^ 0xFF]))


class TestDifferences:
    def test_equal_files_have_none(self, tmp_path, small_tiles):
        built, published = built_and_published(tmp_path, small_tiles)
        assert check_reproducible.differences(built, published) == []

    def test_a_gzip_byte_is_named_as_such(self, tmp_path, small_tiles):
        built, published = built_and_published(tmp_path, small_tiles)
        root = archive.gzip_stream_offsets(built)[0]
        flip(built, root + 9)
        lines = check_reproducible.differences(built, published)
        assert any(f"byte {root + 9}" in line and "root directory" in line and "operating-system" in line for line in lines)
        assert any("content checksums are equal" in line for line in lines)

    def test_a_changed_tile_is_in_the_tile_data(self, tmp_path, small_tiles):
        built, published = built_and_published(tmp_path, small_tiles)
        flip(built, built.stat().st_size - 1)
        lines = check_reproducible.differences(built, published)
        assert any("tile data" in line for line in lines)
        assert any("content checksums differ" in line for line in lines)

    def test_a_leaf_directory_is_named(self, tmp_path):
        built, published = built_and_published(tmp_path, many_tiles())
        leaf = archive.gzip_stream_offsets(built)[-1]
        flip(built, leaf + 9)
        lines = check_reproducible.differences(built, published)
        assert any("leaf directories" in line and "operating-system" in line for line in lines)

    def test_a_byte_is_placed_in_each_archive_when_their_parts_lie_elsewhere(self, tmp_path, small_tiles):
        # Fewer tiles, one of them longer: same file size, but a shorter root directory.
        built = write_archive(tmp_path / "built.pmtiles", many_tiles(120))
        size = built.stat().st_size
        published = next(
            path
            for extra in range(size)
            if (path := write_archive(tmp_path / "published.pmtiles", {**small_tiles, 9: b"9" * extra})).stat().st_size == size
        )
        for path in (built, published):
            archive.normalise_gzip_headers(path)
        ours, theirs = (archive.gzip_stream_offsets(path)[1] + 9 for path in (built, published))
        assert ours != theirs, "the metadata must start elsewhere"
        lines = check_reproducible.differences(built, published, limit=size)
        os_byte = "the operating-system byte of a gzip header"
        assert f"  byte {theirs}: built in the root directory, published in the metadata, {os_byte}" in lines
        assert f"  byte {ours}: built in the metadata, {os_byte}, published in the tile data" in lines

    def test_a_built_file_with_a_broken_header_is_placed_by_the_published_one(self, tmp_path, small_tiles):
        built, published = built_and_published(tmp_path, small_tiles)
        flip(built, 0)
        lines = check_reproducible.differences(built, published)
        assert "  byte 0: published in the header" in lines
        assert any("not a PMTiles version 3 archive" in line for line in lines)

    def test_sizes_that_differ_are_reported_first(self, tmp_path, small_tiles):
        built, published = built_and_published(tmp_path, small_tiles)
        with built.open("ab") as f:
            f.write(b"more")
        lines = check_reproducible.differences(built, published)
        assert "size" in lines[0]
        assert "  after the last part: built 4 bytes, published 0 bytes" in lines

    def test_a_file_that_was_cut_off_has_no_bytes_after_its_last_part(self, tmp_path, small_tiles):
        built, published = built_and_published(tmp_path, small_tiles)
        built.write_bytes(built.read_bytes()[:-3])
        text = "\n".join(check_reproducible.differences(built, published))
        assert "after the last part" not in text
        assert "past the end of the file" in text

    def test_a_long_list_is_cut_short(self, tmp_path):
        built, published = built_and_published(tmp_path, many_tiles(2000))
        size = built.stat().st_size
        for offset in range(size - 200, size):
            flip(built, offset)
        lines = check_reproducible.differences(built, published, limit=10)
        assert any("200 bytes differ" in line for line in lines)
        assert sum("byte " in line and "tile data" in line for line in lines) == 10


class TestWhatDiffers:
    def test_only_the_first_offsets_are_kept_however_many_differ(self, tmp_path):
        built, published = built_and_published(tmp_path, many_tiles(2000))
        size = built.stat().st_size
        for offset in range(size - 5000, size):
            flip(built, offset)
        count, first = check_reproducible._differing_offsets(built, published, limit=7)
        assert count == 5000
        assert first == list(range(size - 5000, size - 4993))

    def test_another_size_still_says_which_part_and_which_tiles(self, tmp_path, small_tiles):
        built = write_archive(tmp_path / "built.pmtiles", {**small_tiles, 6: b"six, but longer than before", 12: b"new"})
        published = write_archive(tmp_path / "published.pmtiles", small_tiles)
        lines = check_reproducible.differences(built, published)
        text = "\n".join(lines)
        assert "size: built" in lines[0]
        assert "tile data: built" in text
        assert "1 changed" in text and "1 only in the built archive" in text and "0 only in the published" in text
        assert "zoom 2: 1 changed, 1 only in the built archive, 0 only in the published one" in text

    def test_changed_metadata_is_named(self, tmp_path, small_tiles):
        built = write_archive(tmp_path / "built.pmtiles", small_tiles, {"name": "ch-test", "attribution": "(c) someone else"})
        published = write_archive(tmp_path / "published.pmtiles", small_tiles)
        text = "\n".join(check_reproducible.differences(built, published))
        assert "the metadata differs" in text and "someone else" in text
        assert "the tiles are equal" in text

    @pytest.mark.parametrize(
        "change, expected",
        [
            ({"tile_size": 256.0}, "tile_size: built 256.0, published 256"),
            ({"note": None}, "note: built null, published (missing)"),
        ],
        ids=["another number format", "a null entry"],
    )
    def test_metadata_is_compared_as_the_checksum_sees_it(self, tmp_path, small_tiles, change, expected):
        # 256 == 256.0 and a missing key reads as None in Python; the checksum tells them apart.
        built = write_archive(tmp_path / "built.pmtiles", small_tiles, {**METADATA, **change})
        published = write_archive(tmp_path / "published.pmtiles", small_tiles)
        text = "\n".join(check_reproducible.differences(built, published))
        assert "the content checksums differ" in text
        assert expected in text

    @pytest.mark.parametrize("endings", [(" modified", " changed"), ("", " modified")], ids=["other end", "longer"])
    def test_long_values_are_cut_where_they_differ(self, tmp_path, small_tiles, endings):
        # Cut at a fixed length, both sides would read the same.
        credit = "Contains data of a publisher with a very long name. " * 4
        built, published = (
            write_archive(tmp_path / f"{i}.pmtiles", small_tiles, {**METADATA, "attribution": credit + end})
            for i, end in enumerate(endings)
        )
        line = next(x for x in check_reproducible.differences(built, published) if "attribution: built" in x)
        ours, theirs = line.split("built ")[1].split(", published ")
        assert ours != theirs
        assert "modified" in line and len(line) < 300

    def test_a_changed_header_field_is_named(self, tmp_path, small_tiles):
        header = {**HEADER, "max_lat_e7": HEADER["max_lat_e7"] + 5}
        built = write_archive(tmp_path / "built.pmtiles", small_tiles, header=header)
        published = write_archive(tmp_path / "published.pmtiles", small_tiles)
        text = "\n".join(check_reproducible.differences(built, published))
        assert "header field max_lat_e7" in text

    def test_a_removed_tile_is_counted(self, tmp_path, small_tiles):
        built = write_archive(tmp_path / "built.pmtiles", {k: v for k, v in small_tiles.items() if k != 9})
        published = write_archive(tmp_path / "published.pmtiles", small_tiles)
        assert "1 only in the published" in "\n".join(check_reproducible.differences(built, published))


class FakeResponse:
    def __init__(self, data: bytes, length: int | None = None):
        self.data, self.position = data, 0
        self.headers = {} if length is None else {"Content-Length": str(length)}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self, size: int) -> bytes:
        block = self.data[self.position : self.position + size]
        self.position += len(block)
        return block


class TestCommand:
    def test_the_published_file_is_downloaded_to_explain_a_difference(self, tmp_path, small_tiles, capsys, monkeypatch):
        built, published = built_and_published(tmp_path, small_tiles)
        expected = archive.sha256_of(published)
        flip(built, archive.gzip_stream_offsets(built)[0] + 9)
        asked = []

        def urlopen(request, timeout):
            asked.append(request.full_url)
            return FakeResponse(published.read_bytes(), published.stat().st_size)

        monkeypatch.setattr(check_reproducible.urllib.request, "urlopen", urlopen)
        url = "https://example.org/releases/download/v0/ch-test-r3.pmtiles"
        assert check_reproducible.run([str(built), "--sha256", expected, "--published", url]) == 1
        assert asked == [url]
        assert "operating-system" in capsys.readouterr().out

    @pytest.mark.parametrize(
        "error", [OSError("connection reset"), http.client.IncompleteRead(b""), http.client.BadStatusLine("nonsense")],
        ids=["OSError", "IncompleteRead", "BadStatusLine"],
    )
    def test_a_download_that_fails_is_said_in_a_sentence(self, tmp_path, small_tiles, capsys, monkeypatch, error):
        built, _ = built_and_published(tmp_path, small_tiles)

        def urlopen(request, timeout):
            raise error

        monkeypatch.setattr(check_reproducible.urllib.request, "urlopen", urlopen)
        code = check_reproducible.run([str(built), "--sha256", "0" * 64, "--published", "https://example.org/x.pmtiles"])
        out = capsys.readouterr().out
        assert code == 1
        assert "could not be read" in out and str(error) in out

    def test_a_download_that_breaks_off_does_not_blame_the_published_file(self, tmp_path, small_tiles, capsys, monkeypatch):
        # http.client returns an empty block for a connection closed early; it raises nothing.
        built, published = built_and_published(tmp_path, small_tiles)
        data = published.read_bytes()

        def urlopen(request, timeout):
            return FakeResponse(data[:100], len(data))

        monkeypatch.setattr(check_reproducible.urllib.request, "urlopen", urlopen)
        expected = archive.sha256_of(published)
        flip(built, built.stat().st_size - 1)
        code = check_reproducible.run([str(built), "--sha256", expected, "--published", "https://example.org/x.pmtiles"])
        out = capsys.readouterr().out
        assert code == 1
        assert f"ended after 100 of {len(data)} bytes" in out
        assert "does not have the expected checksum" not in out

    def test_a_character_the_output_cannot_hold_does_not_lose_the_explanation(self, tmp_path, small_tiles, monkeypatch):
        # Output sent to a file on Windows is cp1252, which has no "\u0141".
        built = write_archive(tmp_path / "built.pmtiles", small_tiles, {**METADATA, "attribution": "\u0141\u00f3d\u017a"})
        published = write_archive(tmp_path / "published.pmtiles", small_tiles)
        raw = io.BytesIO()
        monkeypatch.setattr(check_reproducible.sys, "stdout", io.TextIOWrapper(raw, encoding="cp1252", write_through=True))
        code = check_reproducible.run([str(built), "--sha256", archive.sha256_of(published), "--published", str(published)])
        out = raw.getvalue().decode("cp1252")
        assert code == 1
        assert "\\u0141\u00f3d" in out and "the content checksums differ" in out
        assert "could not be read" not in out

    def test_a_built_file_that_is_missing_is_said_in_a_sentence(self, tmp_path, capsys):
        code = check_reproducible.run([str(tmp_path / "build" / "ch-rotsee.pmtiles"), "--sha256", "0" * 64])
        assert code == 1
        assert "does not exist" in capsys.readouterr().out

    def test_the_checksum_may_be_typed_in_upper_case_or_with_spaces(self, tmp_path, small_tiles):
        built, _ = built_and_published(tmp_path, small_tiles)
        typed = "  " + archive.sha256_of(built).upper() + "\n"
        assert check_reproducible.run([str(built), "--sha256", typed]) == 0

    def test_a_checksum_that_is_none_is_refused(self, tmp_path, small_tiles, capsys):
        built, _ = built_and_published(tmp_path, small_tiles)
        with pytest.raises(SystemExit) as stopped:
            check_reproducible.run([str(built), "--sha256", "c84e5daf"])
        assert stopped.value.code == 2
        assert "64 hex digits" in capsys.readouterr().err

    def test_the_right_checksum_passes_without_the_published_file(self, tmp_path, small_tiles, capsys):
        built, _ = built_and_published(tmp_path, small_tiles)
        code = check_reproducible.run([str(built), "--sha256", archive.sha256_of(built)])
        assert code == 0
        assert "byte for byte" in capsys.readouterr().out

    def test_a_wrong_checksum_fails_and_explains(self, tmp_path, small_tiles, capsys):
        built, published = built_and_published(tmp_path, small_tiles)
        expected = archive.sha256_of(published)
        flip(built, archive.gzip_stream_offsets(built)[0] + 9)
        code = check_reproducible.run([str(built), "--sha256", expected, "--published", str(published)])
        out = capsys.readouterr().out
        assert code == 1
        assert "operating-system" in out

    def test_a_wrong_checksum_fails_without_the_published_file_too(self, tmp_path, small_tiles):
        built, _ = built_and_published(tmp_path, small_tiles)
        assert check_reproducible.run([str(built), "--sha256", "0" * 64]) == 1

    def test_a_published_file_with_another_checksum_is_refused(self, tmp_path, small_tiles, capsys):
        # Comparing with the wrong file would explain nothing.
        built, published = built_and_published(tmp_path, small_tiles)
        flip(built, built.stat().st_size - 1)
        code = check_reproducible.run([str(built), "--sha256", "0" * 64, "--published", str(published)])
        assert code == 1
        assert "does not have the expected checksum" in capsys.readouterr().out
