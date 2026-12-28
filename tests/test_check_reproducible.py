"""Comparing a rebuilt archive with the published one."""

from __future__ import annotations

import archive
import check_reproducible
from conftest import many_tiles, write_archive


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

    def test_sizes_that_differ_are_reported_first(self, tmp_path, small_tiles):
        built, published = built_and_published(tmp_path, small_tiles)
        with built.open("ab") as f:
            f.write(b"more")
        lines = check_reproducible.differences(built, published)
        assert "size" in lines[0]

    def test_a_long_list_is_cut_short(self, tmp_path):
        built, published = built_and_published(tmp_path, many_tiles(2000))
        size = built.stat().st_size
        for offset in range(size - 200, size):
            flip(built, offset)
        lines = check_reproducible.differences(built, published, limit=10)
        assert any("200 bytes differ" in line for line in lines)
        assert sum("byte " in line and "tile data" in line for line in lines) == 10


class TestCommand:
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
