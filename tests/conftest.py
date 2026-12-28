"""Shared helpers for the tests: small PMTiles archives written on the fly."""

from __future__ import annotations

import random
from pathlib import Path

import pytest
from pmtiles.tile import Compression, TileType
from pmtiles.writer import Writer

HEADER = {
    "tile_type": TileType.WEBP,
    "tile_compression": Compression.NONE,
    "min_zoom": 10,
    "max_zoom": 12,
    "min_lon_e7": 83000000,
    "min_lat_e7": 470600000,
    "max_lon_e7": 83300000,
    "max_lat_e7": 470800000,
    "center_zoom": 10,
    "center_lon_e7": 83150000,
    "center_lat_e7": 470700000,
}
METADATA = {
    "name": "ch-test",
    "encoding": "terrarium-webp",
    "tile_size": 256,
    "attribution": "(c) test",
}


def write_archive(path: Path, tiles: dict[int, bytes], metadata=None, header=None) -> Path:
    """Writes tiles (tile id -> bytes) with the pmtiles writer, as the build does."""
    with path.open("wb") as f:
        writer = Writer(f)
        for tile_id in sorted(tiles):
            writer.write_tile(tile_id, tiles[tile_id])
        writer.finalize(dict(HEADER if header is None else header), dict(METADATA if metadata is None else metadata))
    return path


def many_tiles(count: int = 30000, seed: int = 7) -> dict[int, bytes]:
    """Enough tiles, with irregular ids and sizes, that the writer has to move
    the directory out of the root into leaf directories."""
    rng = random.Random(seed)
    tiles: dict[int, bytes] = {}
    tile_id = 0
    for _ in range(count):
        tile_id += rng.randint(1, 9)
        tiles[tile_id] = tile_id.to_bytes(4, "big") + bytes(rng.randrange(256) for _ in range(rng.randint(1, 24)))
    return tiles


@pytest.fixture
def small_tiles() -> dict[int, bytes]:
    return {5: b"five", 6: b"six-six", 9: b"nine"}
