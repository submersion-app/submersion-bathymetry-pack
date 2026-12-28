"""The committed catalogue: split, load, assemble."""

from __future__ import annotations

import copy
import hashlib
import json

import pytest

import catalogue
import sample


class TestSplit:
    def test_it_writes_one_file_per_lake_and_outline(self, tmp_path):
        sample.split_into(tmp_path)
        assert sorted(p.name for p in (tmp_path / "waters").iterdir()) == [
            "ch-aegerisee.json", "ch-rotsee.json", "no-zzz-vatnet.json",
        ]
        assert sorted(p.name for p in (tmp_path / "outlines").iterdir()) == [
            "ch-aegerisee.geojson", "ch-rotsee.geojson", "no-zzz-vatnet.geojson",
        ]
        assert (tmp_path / "sources.json").exists()

    def test_a_lake_file_is_the_manifest_entry_readable_and_in_its_own_key_order(self, tmp_path):
        sample.split_into(tmp_path)
        text = (tmp_path / "waters" / "ch-aegerisee.json").read_text("utf-8")
        assert text.endswith("}\n")
        assert '"name": "Ägerisee"' in text  # not escaped
        assert "\n  " in text  # indented, so a change is a small diff
        entry = json.loads(text)
        assert entry == sample.WATERS[1]
        assert list(entry) == list(sample.WATERS[1])

    def test_an_outline_file_is_that_lakes_feature(self, tmp_path):
        sample.split_into(tmp_path)
        feature = json.loads((tmp_path / "outlines" / "ch-rotsee.geojson").read_text("utf-8"))
        assert feature == sample.outlines()["features"][0]

    def test_sources_keep_their_order(self, tmp_path):
        cat = sample.split_into(tmp_path)
        assert cat.sources == sample.SOURCES

    def test_it_refuses_a_catalogue_that_already_has_lakes(self, tmp_path):
        sample.split_into(tmp_path)
        with pytest.raises(catalogue.CatalogueError, match="already"):
            catalogue.split(sample.manifest(), sample.outlines(), tmp_path)

    def test_a_lake_without_an_outline_stops_the_split(self, tmp_path):
        outlines = sample.outlines()
        del outlines["features"][0]
        with pytest.raises(catalogue.CatalogueError, match="ch-rotsee"):
            catalogue.split(sample.manifest(), outlines, tmp_path)

    def test_an_outline_listed_twice_stops_the_split(self, tmp_path):
        outlines = sample.outlines()
        outlines["features"].append(copy.deepcopy(outlines["features"][0]))
        with pytest.raises(catalogue.CatalogueError, match="ch-rotsee.*twice"):
            catalogue.split(sample.manifest(), outlines, tmp_path)
        assert not (tmp_path / "sources.json").exists()

    def test_an_id_that_could_leave_the_folder_stops_the_split(self, tmp_path):
        manifest, outlines = sample.manifest(), sample.outlines()
        manifest["waters"][0]["id"] = outlines["features"][1]["id"] = "../escape"
        with pytest.raises(catalogue.CatalogueError, match="id"):
            catalogue.split(manifest, outlines, tmp_path)
        assert not (tmp_path.parent / "escape.json").exists()


class TestRoundTrip:
    def test_split_then_assemble_gives_back_the_originals(self, tmp_path):
        cat = sample.split_into(tmp_path)
        assert catalogue.round_trip_differences(sample.manifest(), sample.outlines(), cat) == []

    def test_the_schema_0_form_equals_the_original_but_for_order_and_outlines(self, tmp_path):
        cat = sample.split_into(tmp_path)
        original = sample.manifest()
        built = catalogue.build_release(cat, "2026.12.28", sample.REPO)
        mirror = catalogue.schema0(built.manifest)
        assert mirror["sources"] == original["sources"]
        assert mirror["waters"] == sorted(original["waters"], key=lambda w: w["id"])
        for mine, theirs in zip(mirror["waters"], sorted(original["waters"], key=lambda w: w["id"])):
            assert list(mine) == list(theirs)
        # Nothing else differs; the waters differ in their order only (checked above).
        assert {k for k in mirror if mirror[k] != original[k]} == {"release", "generated", "outlines", "waters"}
        assert list(mirror) == list(original)

    def test_put_back_in_the_published_order_it_is_the_published_file(self, tmp_path):
        cat = sample.split_into(tmp_path)
        published = json.dumps(sample.manifest(), ensure_ascii=False).encode("utf-8")
        assert catalogue.as_published(cat, sample.manifest()) == published

    def test_a_number_written_differently_is_not_the_published_file(self, tmp_path):
        cat = sample.split_into(tmp_path)
        published = sample.manifest()
        published["waters"][0]["waterLevelM"] = 120  # 120 and 120.0 are equal, their text is not
        assert catalogue.as_published(cat, published) != json.dumps(published, ensure_ascii=False).encode("utf-8")

    @pytest.mark.parametrize(
        "damage, expected",
        [
            (lambda cat: cat.waters["ch-rotsee"].__setitem__("waterLevelM", 1.0), "ch-rotsee"),
            (lambda cat: cat.waters.pop("no-zzz-vatnet"), "no-zzz-vatnet"),
            (lambda cat: cat.sources.pop(), "sources"),
            (lambda cat: cat.outlines["ch-rotsee"]["geometry"]["coordinates"][0][0][0].__setitem__(0, 9.9), "outline"),
            (lambda cat: cat.waters["ch-rotsee"].update({"asset": cat.waters["ch-rotsee"].pop("asset"), "name": cat.waters["ch-rotsee"].pop("name")}), "key order"),
        ],
        ids=["value", "missing lake", "sources", "outline", "key order"],
    )
    def test_a_difference_is_reported(self, tmp_path, damage, expected):
        cat = sample.split_into(tmp_path)
        damage(cat)
        problems = catalogue.round_trip_differences(sample.manifest(), sample.outlines(), cat)
        assert problems and any(expected in p for p in problems)


    def test_a_lake_or_outline_published_twice_is_reported(self, tmp_path):
        cat = sample.split_into(tmp_path)
        manifest, outlines = sample.manifest(), sample.outlines()
        manifest["waters"].append(copy.deepcopy(manifest["waters"][0]))
        outlines["features"].append(copy.deepcopy(outlines["features"][0]))
        problems = catalogue.round_trip_differences(manifest, outlines, cat)
        assert any("no-zzz-vatnet" in p and "manifest" in p and "twice" in p for p in problems), problems
        assert any("ch-rotsee" in p and "outline" in p and "twice" in p for p in problems), problems


class TestAssemble:
    def test_the_manifest_is_schema_version_1(self, tmp_path):
        built = catalogue.build_release(sample.split_into(tmp_path), "2026.12.28", sample.REPO)
        manifest = built.manifest
        assert list(manifest) == ["schemaVersion", "release", "generated", "outlines", "sources", "waters"]
        assert manifest["schemaVersion"] == 1
        assert manifest["release"] == "2026.12.28"
        assert manifest["generated"] == "2026-12-28"
        assert "prototype" not in manifest

    def test_waters_and_outlines_are_sorted_by_id(self, tmp_path):
        built = catalogue.build_release(sample.split_into(tmp_path), "2026.12.28", sample.REPO)
        ids = ["ch-aegerisee", "ch-rotsee", "no-zzz-vatnet"]
        assert [w["id"] for w in built.manifest["waters"]] == ids
        outlines = json.loads(built.outlines_bytes)
        assert outlines["type"] == "FeatureCollection"
        assert [f["id"] for f in outlines["features"]] == ids

    def test_the_outlines_entry_describes_the_assembled_file(self, tmp_path):
        built = catalogue.build_release(sample.split_into(tmp_path), "2026.12.28.2", sample.REPO)
        assert built.manifest["outlines"] == {
            "url": f"{sample.BASE}/2026.12.28.2/outlines.geojson",
            "size": len(built.outlines_bytes),
            "sha256": hashlib.sha256(built.outlines_bytes).hexdigest(),
        }

    def test_catalogue_only_fields_are_left_out(self, tmp_path):
        cat = sample.split_into(tmp_path)
        cat.waters["ch-rotsee"]["contentSha256"] = "e" * 64
        cat.waters["ch-rotsee"]["build"] = {"commit": "abc"}
        built = catalogue.build_release(cat, "2026.12.28", sample.REPO)
        rotsee = built.manifest["waters"][1]
        assert rotsee == sample.WATERS[2]
        assert "contentSha256" in cat.waters["ch-rotsee"], "the catalogue itself is not changed"

    def test_the_files_are_written_as_the_published_ones_are(self, tmp_path):
        built = catalogue.build_release(sample.split_into(tmp_path), "2026.12.28", sample.REPO)
        assert built.manifest_bytes == json.dumps(built.manifest, ensure_ascii=False).encode("utf-8")
        assert "Ägerisee".encode("utf-8") in built.manifest_bytes
        assert b", " not in built.outlines_bytes and b": " not in built.outlines_bytes  # compact

    def test_a_value_that_is_not_json_is_never_written(self, tmp_path):
        cat = sample.split_into(tmp_path)
        cat.waters["no-zzz-vatnet"]["bedSurvey"]["contourIntervalM"] = float("nan")
        with pytest.raises(catalogue.CatalogueError, match="not a finite number"):
            catalogue.build_release(cat, "2026.12.28", sample.REPO)
        with pytest.raises(catalogue.CatalogueError, match="not a finite number"):
            catalogue.write_water(tmp_path, cat.waters["no-zzz-vatnet"])
        cat = sample.split_into(tmp_path / "again")
        cat.outlines["ch-rotsee"]["geometry"]["coordinates"][0][0][1][0] = float("inf")
        with pytest.raises(catalogue.CatalogueError, match="not a finite number"):
            catalogue.build_release(cat, "2026.12.28", sample.REPO)

    def test_assembling_twice_gives_the_same_bytes(self, tmp_path):
        cat = sample.split_into(tmp_path)
        one = catalogue.build_release(cat, "2026.12.28", sample.REPO)
        two = catalogue.build_release(catalogue.load(tmp_path), "2026.12.28", sample.REPO)
        assert (one.manifest_bytes, one.outlines_bytes) == (two.manifest_bytes, two.outlines_bytes)

    def test_generated_can_be_given_for_a_tag_without_a_date(self, tmp_path):
        cat = sample.split_into(tmp_path)
        assert catalogue.build_release(cat, "trial", sample.REPO, generated="2026-01-02").manifest["generated"] == "2026-01-02"
        with pytest.raises(catalogue.CatalogueError, match="generated"):
            catalogue.build_release(cat, "trial", sample.REPO)


    @pytest.mark.parametrize("generated", ["tomorrow", "2026-02-30", "20260102", "2026-01-02\n", ""])
    def test_generated_has_to_be_a_date(self, tmp_path, generated):
        with pytest.raises(catalogue.CatalogueError, match="YYYY-MM-DD"):
            catalogue.build_release(sample.split_into(tmp_path), "trial", sample.REPO, generated=generated)

    @pytest.mark.parametrize("tag", ["trial x", "a/b", "", "-x", "trial\n"])
    def test_a_tag_has_to_fit_into_a_url(self, tmp_path, tag):
        with pytest.raises(catalogue.CatalogueError, match="tag"):
            catalogue.build_release(sample.split_into(tmp_path), tag, sample.REPO, generated="2026-01-02")


class TestSchema0:
    def test_it_is_the_same_manifest_marked_as_the_prototype_format(self, tmp_path):
        built = catalogue.build_release(sample.split_into(tmp_path), "2026.12.28", sample.REPO)
        mirror = catalogue.schema0(built.manifest)
        assert list(mirror) == ["schemaVersion", "release", "generated", "prototype", "outlines", "sources", "waters"]
        assert mirror["schemaVersion"] == 0 and mirror["prototype"] is True
        for key in ("release", "generated", "outlines", "sources", "waters"):
            assert mirror[key] == built.manifest[key]
        assert built.manifest["schemaVersion"] == 1, "the input is left alone"

    def test_only_a_version_1_manifest_is_accepted(self):
        with pytest.raises(catalogue.CatalogueError, match="schema version 1"):
            catalogue.schema0(sample.manifest())


class TestLoad:
    def test_files_are_keyed_by_their_name(self, tmp_path):
        cat = sample.split_into(tmp_path)
        assert sorted(cat.waters) == sorted(cat.outlines) == ["ch-aegerisee", "ch-rotsee", "no-zzz-vatnet"]

    def test_a_file_that_is_not_json_names_itself(self, tmp_path):
        sample.split_into(tmp_path)
        (tmp_path / "waters" / "ch-rotsee.json").write_text("{", "utf-8")
        with pytest.raises(catalogue.CatalogueError, match="ch-rotsee.json"):
            catalogue.load(tmp_path)

    @pytest.mark.parametrize(
        "stray",
        ["waters/ch-rotsee.json.bak", "waters/ch-rotsee.JSON5", "waters/ch-rotsee.geojson", "waters/more/ch-rotsee.json",
         "outlines/ch-rotsee.json", "ch-rotsee.json", "ch-rotsee.geojson"],
    )
    def test_a_file_that_would_be_left_out_stops_the_load(self, tmp_path, stray):
        sample.split_into(tmp_path)
        path = tmp_path.joinpath(*stray.split("/"))
        path.parent.mkdir(exist_ok=True)
        path.write_text("{}", "utf-8")
        with pytest.raises(catalogue.CatalogueError, match="does not belong"):
            catalogue.load(tmp_path)

    def test_hidden_files_and_the_readme_are_no_problem(self, tmp_path):
        sample.split_into(tmp_path)
        (tmp_path / "README.md").write_text("x", "utf-8")
        for folder in (tmp_path, tmp_path / "waters", tmp_path / "outlines"):
            (folder / ".DS_Store").write_bytes(b"x")
        assert len(catalogue.load(tmp_path).waters) == 3

    def test_a_field_written_twice_is_refused(self, tmp_path):
        sample.split_into(tmp_path)
        path = tmp_path / "waters" / "ch-rotsee.json"
        text = path.read_text("utf-8")
        path.write_text(text.replace('"waterLevelM": 419.25', '"waterLevelM": 419.25, "waterLevelM": 1.0'), "utf-8")
        with pytest.raises(catalogue.CatalogueError, match="ch-rotsee.json.*waterLevelM.*twice"):
            catalogue.load(tmp_path)

    def test_a_missing_catalogue_says_so(self, tmp_path):
        with pytest.raises(catalogue.CatalogueError, match="sources.json"):
            catalogue.load(tmp_path / "nothing")

    def test_writing_a_lake_again_changes_no_byte(self, tmp_path):
        cat = sample.split_into(tmp_path)
        path = tmp_path / "waters" / "ch-aegerisee.json"
        before = path.read_bytes()
        catalogue.write_water(tmp_path, cat.waters["ch-aegerisee"])
        assert path.read_bytes() == before


class TestTagsAndStores:
    @pytest.mark.parametrize("tag", ["2026.12.28", "2026.12.28.2", "2027.01.05.11"])
    def test_dated_tags(self, tag):
        assert catalogue.is_dated(tag)
        assert catalogue.generated_for(tag) == tag[:10].replace(".", "-")

    @pytest.mark.parametrize("tag", ["v0", "2026.12.0", "2026.13.01", "2026.12.28.1", "2026.12.28.0", "2026.02.30", "store-2026.12.28", "2026.12.28-rc", "2026.12.28\n", "\u0662026.12.28"])
    def test_tags_that_are_not_dated_releases(self, tag):
        assert not catalogue.is_dated(tag)

    @pytest.mark.parametrize("tag", ["v0", "v0-b", "v0-c", "store-2026.12.28-de-helenesee", "store-1"])
    def test_stores(self, tag):
        assert catalogue.is_store(tag)

    @pytest.mark.parametrize("tag", ["v1", "v0-d", "2026.12.28", "store-", "Store-1", "proto-rotsee-1", "store-a/b", "store-a\n"])
    def test_tags_that_are_no_store(self, tag):
        assert not catalogue.is_store(tag)

    def test_an_asset_url_is_taken_apart(self):
        assert catalogue.parse_asset_url(f"{sample.BASE}/v0-b/no-x-r2.pmtiles") == (sample.REPO, "v0-b", "no-x-r2.pmtiles")
        for url in (
            "http://github.com/a/b/releases/download/v0/x.pmtiles",
            "https://example.org/a/b/releases/download/v0/x.pmtiles",
            f"{sample.BASE}/v0/sub/x.pmtiles",
            f"{sample.BASE}/v0/x.pmtiles?download=1",
            f"{sample.BASE}/v0/",
            f"{sample.BASE}/v0/no-x-r2.pmtiles\n",
        ):
            assert catalogue.parse_asset_url(url) is None, url
