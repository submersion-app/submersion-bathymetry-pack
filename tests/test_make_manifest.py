"""The countries of a border water, from the build to the manifest.

main() runs on small archives written here: nothing is downloaded, and the
two lookups that would need the original data or GitHub are not made."""

from __future__ import annotations

import json
import sys

import pytest

import make_manifest
from conftest import write_archive

BASE = "https://example.org/pack"


def published_level(**fields) -> dict:
    """A level file as the build scripts of other publishers write it."""
    return {
        "id": "no-test-lake",
        "name": "Test lake",
        "country": "NO",
        "sourceId": "nve-dybdekart",
        "bbox": [12.4, 60.0, 12.5, 60.1],
        "waterLevelM": 100.0,
        "method": "published",
        **fields,
    }


@pytest.fixture
def make(tmp_path, monkeypatch, small_tiles):
    """Runs make_manifest on these level files and returns its waters by id."""
    monkeypatch.chdir(tmp_path)
    folder = tmp_path / "build" / "trial"
    folder.mkdir(parents=True)

    def run(levels: dict[str, dict]) -> dict[str, dict]:
        for water_id, level in levels.items():
            write_archive(folder / f"{water_id}.pmtiles", small_tiles)
            (folder / f"{water_id}-level.json").write_text(json.dumps(level), "utf-8")
        arguments = ["--release", "trial", "--base-url", BASE, "--previous", "none", "--published", "none"]
        monkeypatch.setattr(sys, "argv", ["make_manifest.py", *arguments])
        make_manifest.main()
        manifest = json.loads((folder / "upload" / "manifest.json").read_text("utf-8"))
        return {water["id"]: water for water in manifest["waters"]}

    return run


def test_the_countries_of_a_level_file_reach_the_manifest(make):
    water = make({"no-test-lake": published_level(countries=["NO", "SE"])})["no-test-lake"]
    assert water["countries"] == ["NO", "SE"]
    assert list(water)[:4] == ["id", "name", "country", "countries"]


def test_a_water_in_one_country_has_no_countries_field(make):
    assert "countries" not in make({"no-test-lake": published_level()})["no-test-lake"]


def test_a_rebuilt_water_keeps_the_countries_the_catalogue_lists(make):
    level = published_level(id="no-vaggatem-2441", name="Vaggetem")
    assert make({"no-vaggatem-2441": level})["no-vaggatem-2441"]["countries"] == ["NO", "RU"]


def test_the_catalogue_wins_over_an_older_list_in_a_level_file(make):
    level = published_level(id="no-vaggatem-2441", name="Vaggetem", countries=["NO", "FI"])
    assert make({"no-vaggatem-2441": level})["no-vaggatem-2441"]["countries"] == ["NO", "RU"]


def test_a_list_removed_from_the_catalogue_does_not_come_back(make, capsys):
    # The catalogue holds this lake and lists no countries for it.
    level = published_level(id="no-altevatnet-2396", name="Altevatnet", countries=["NO", "SE"])
    assert "countries" not in make({"no-altevatnet-2396": level})["no-altevatnet-2396"]
    assert "WARNING no-altevatnet-2396: the level file lists countries ['NO', 'SE']" in capsys.readouterr().out


def test_a_level_file_that_agrees_with_the_catalogue_gives_no_warning(make, capsys):
    level = published_level(id="no-vaggatem-2441", name="Vaggetem", countries=["NO", "RU"])
    make({"no-vaggatem-2441": level})
    assert "WARNING" not in capsys.readouterr().out


def test_a_rebuilt_swiss_lake_keeps_them_too(make, tmp_path, monkeypatch):
    cache = tmp_path / "cache"
    cache.mkdir()
    (cache / "swissbathy3d_bodensee_test.zip").touch()
    monkeypatch.setattr(make_manifest, "lake_bounds_lv95", lambda path: (2740000, 1260000, 2760000, 1280000))
    level = {"method": make_manifest.LEVEL_METHOD, "waterLevelM": 395.5, "bedTopM": 395.0, "modeShare": 0.9}
    assert make({"ch-bodensee": level})["ch-bodensee"]["countries"] == ["CH", "DE", "AT"]


@pytest.mark.parametrize(
    "fields",
    [
        {"country": "no"},
        {"countries": ["NO", "se"]},
        {"countries": ["NO", "SWE"]},
        {"countries": ["NO", "SE\n"]},
        {"countries": ["NO", None]},
        {"countries": ["NO", "SE", "SE"]},
        {"countries": []},
        {"countries": "SE"},
    ],
)
def test_an_invalid_code_stops_the_build(make, fields):
    with pytest.raises(SystemExit, match="no-test-lake: countr"):
        make({"no-test-lake": published_level(**fields)})
