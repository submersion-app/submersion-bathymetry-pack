"""The checker: what a catalogue must satisfy before anything is released."""

from __future__ import annotations

import copy
import io
import json
import sys

import pytest

import assemble
import catalogue
import check_catalogue
import sample

GIB = 1 << 30


@pytest.fixture
def cat(tmp_path):
    return sample.checked_into(tmp_path)


def problems_after(cat, change) -> list[str]:
    change(cat)
    return check_catalogue.check(cat, sample.REPO)


def test_the_sample_has_no_problems(cat):
    assert check_catalogue.check(cat, sample.REPO) == []


def test_the_schema_file_is_itself_a_valid_schema():
    from jsonschema import Draft202012Validator

    Draft202012Validator.check_schema(check_catalogue.load_schema())


class TestWaters:
    @pytest.mark.parametrize(
        "change, expected",
        [
            (lambda w: w.__setitem__("id", "ch-other"), "file is named ch-rotsee"),
            (lambda w: w.pop("name"), "'name' is a required property"),
            (lambda w: w.__setitem__("name", "  "), "name"),
            (lambda w: w.__setitem__("country", "ch"), "country"),
            (lambda w: w.__setitem__("country", "NO"), "id does not start with its country"),
            (lambda w: w.__setitem__("countries", ["CH", "de"]), "countries"),
            (lambda w: w.__setitem__("bbox", [8.3, 47.06, 8.33]), "bbox"),
            (lambda w: w.__setitem__("bbox", [8.33, 47.06, 8.30, 47.08]), "west is not left of east"),
            (lambda w: w.__setitem__("bbox", [8.30, 47.08, 8.33, 47.06]), "south is not below north"),
            (lambda w: w.__setitem__("bbox", [8.30, 47.06, 8.33, 95.0]), "outside the globe"),
            (lambda w: w.__setitem__("bbox", [8.30, 47.06, 28.33, 47.08]), "wider or taller than"),
            (lambda w: w.__setitem__("bbox", [8.30, float("nan"), 8.33, 47.08]), "bbox"),
            (lambda w: w.__setitem__("waterLevelM", "419"), "waterLevelM"),
            (lambda w: w.__setitem__("waterLevelM", 41900.0), "waterLevelM"),
            (lambda w: w.__setitem__("minZoom", 18), "minZoom is above maxZoom"),
            (lambda w: w.__setitem__("maxZoom", 17.5), "maxZoom"),
            (lambda w: w.__setitem__("sourceDatetime", "2014"), "sourceDatetime"),
            (lambda w: w.__setitem__("sourceId", "unknown-source"), "sourceId 'unknown-source' is not in the sources"),
            (lambda w: w.__setitem__("shoreSourceId", "unknown-source"), "shoreSourceId 'unknown-source' is not in the sources"),
            (lambda w: w.__setitem__("elevationReference", "something"), "elevationReference"),
            (lambda w: w.__setitem__("bedSurvey", {"method": "x"}), "interpolated"),
            (lambda w: w.__setitem__("surprise", 1), "surprise"),
            (lambda w: w.pop("contentSha256"), "contentSha256 is missing"),
            (lambda w: w.__setitem__("contentSha256", "ABC"), "contentSha256"),
            (lambda w: w.__setitem__("build", "yesterday"), "build is not an object"),
        ],
    )
    def test_a_bad_lake_is_reported_under_its_id(self, cat, change, expected):
        problems = problems_after(cat, lambda c: change(c.waters["ch-rotsee"]))
        assert any(p.startswith("ch-rotsee") and expected in p for p in problems), problems

    @pytest.mark.parametrize(
        "change, expected",
        [
            (lambda a: a.__setitem__("url", "https://example.org/ch-rotsee-r3.pmtiles"), "url"),
            (lambda a: a.__setitem__("url", f"https://github.com/someone/else/releases/download/v0/ch-rotsee-r3.pmtiles"), "not a release asset of submersion-app/submersion-bathymetry-pack"),
            (lambda a: a.__setitem__("url", f"{sample.BASE}/2026.12.28/ch-rotsee-r3.pmtiles"), "2026.12.28 is not an archive store"),
            (lambda a: a.__setitem__("url", f"{sample.BASE}/v0/ch-rotsee.pmtiles"), "is not named ch-rotsee-r<revision>.pmtiles"),
            (lambda a: a.__setitem__("url", f"{sample.BASE}/v0/ch-rotsee-r0.pmtiles"), "is not named ch-rotsee-r<revision>.pmtiles"),
            (lambda a: a.__setitem__("url", f"{sample.BASE}/v0/ch-aegerisee-r4.pmtiles"), "is not named ch-rotsee-r<revision>.pmtiles"),
            (lambda a: a.__setitem__("size", 0), "size"),
            (lambda a: a.__setitem__("size", 2 * GIB), "2 GiB"),
            (lambda a: a.__setitem__("sha256", "C" * 64), "sha256"),
            (lambda a: a.pop("sha256"), "sha256"),
        ],
    )
    def test_a_bad_archive_entry_is_reported(self, cat, change, expected):
        problems = problems_after(cat, lambda c: change(c.waters["ch-rotsee"]["asset"]))
        assert any(p.startswith("ch-rotsee") and expected in p for p in problems), problems

    @pytest.mark.parametrize(
        "change",
        [
            lambda w: w.pop("id"),
            lambda w: w.__setitem__("id", 5),
            lambda w: w.__setitem__("id", ["ch-rotsee"]),
            lambda w: w.__setitem__("sourceId", ["swissbathy3d"]),
            lambda w: w.__setitem__("country", None),
            lambda w: w.__setitem__("bbox", [8.30, 47.06, 10**400, 47.08]),
            lambda w: w.__setitem__("bbox", "8.3,47.06,8.33,47.08"),
            lambda w: w.__setitem__("asset", "ch-rotsee-r3.pmtiles"),
            lambda w: w.__setitem__("asset", {"url": 5, "size": "big", "sha256": None}),
            lambda w: w.__setitem__("waterLevelM", 10**400),
        ],
        ids=["no id", "id a number", "id a list", "sourceId a list", "country null", "huge bbox value",
             "bbox a string", "asset a string", "asset of wrong types", "huge water level"],
    )
    def test_a_malformed_lake_is_reported_and_never_crashes_the_checker(self, cat, change):
        problems = problems_after(cat, lambda c: change(c.waters["ch-rotsee"]))
        assert any(p.startswith("ch-rotsee") for p in problems), problems

    @pytest.mark.parametrize(
        "change, expected",
        [
            (lambda w: w.__setitem__("waterLevelM", float("nan")), "waterLevelM"),
            (lambda w: w["bedSurvey"].__setitem__("contourIntervalM", float("nan")), "bedSurvey/contourIntervalM is not a finite number"),
            (lambda w: w["bedSurvey"].__setitem__("contourIntervalM", float("inf")), "bedSurvey/contourIntervalM is not a finite number"),
        ],
    )
    def test_a_value_that_is_not_json_is_reported(self, cat, change, expected):
        # Python reads and writes NaN and Infinity; JSON, and the app, do not know them.
        problems = problems_after(cat, lambda c: change(c.waters["no-zzz-vatnet"]))
        assert any(p.startswith("no-zzz-vatnet") and expected in p for p in problems), problems

    @pytest.mark.parametrize(
        "change, expected",
        [
            (lambda w: w.__setitem__("minZoom", 10.0), "minZoom is written as 10.0"),
            (lambda w: w.__setitem__("maxZoom", 17.0), "maxZoom is written as 17.0"),
            (lambda w: w["asset"].__setitem__("size", 5166942.0), "asset size is written as 5166942.0"),
        ],
    )
    def test_a_whole_number_written_with_a_decimal_point_is_reported(self, cat, change, expected):
        # The app reads these as integers and rejects the whole manifest otherwise.
        problems = problems_after(cat, lambda c: change(c.waters["ch-rotsee"]))
        assert any(p.startswith("ch-rotsee") and expected in p for p in problems), problems

    @pytest.mark.parametrize(
        "change, field",
        [
            (lambda w: w["asset"].__setitem__("sha256", "c" * 64 + "\n"), "asset/sha256"),
            (lambda w: w.__setitem__("contentSha256", "c" * 64 + "\n"), "contentSha256"),
            (lambda w: w.__setitem__("sourceDatetime", "2014-01-01T00:00:00Z\n"), "sourceDatetime"),
            (lambda w: w.__setitem__("name", "Rot\tsee"), "name"),
            (lambda w: w.__setitem__("name", "Rot\ud800see"), "name"),
        ],
        ids=["archive checksum", "content checksum", "survey date", "tab in the name", "half a character"],
    )
    def test_a_string_the_app_cannot_use_is_reported(self, cat, change, field):
        # A pattern's $ also matches before a last line break in Python, but not in the app.
        problems = problems_after(cat, lambda c: change(c.waters["ch-rotsee"]))
        assert any(p.startswith(f"ch-rotsee: {field} holds") for p in problems), problems

    @pytest.mark.parametrize("value", ["2014-13-01T00:00:00Z", "2014-02-30T00:00:00Z", "2014-01-01T99:00:00Z"])
    def test_a_survey_date_that_does_not_exist_is_reported(self, cat, value):
        problems = problems_after(cat, lambda c: c.waters["ch-rotsee"].__setitem__("sourceDatetime", value))
        assert any(p.startswith("ch-rotsee") and "sourceDatetime" in p for p in problems), problems

    def test_a_new_store_is_accepted(self, cat):
        url = f"{sample.BASE}/store-2026.12.28-ch-rotsee/ch-rotsee-r4.pmtiles"
        assert problems_after(cat, lambda c: c.waters["ch-rotsee"]["asset"].__setitem__("url", url)) == []

    def test_two_lakes_cannot_share_an_archive(self, cat):
        def share(c):
            c.waters["ch-rotsee"]["asset"]["url"] = c.waters["ch-aegerisee"]["asset"]["url"]

        problems = problems_after(cat, share)
        assert any("ch-aegerisee" in p and "ch-rotsee" in p and "same archive" in p for p in problems), problems

    def test_the_content_checksum_can_be_optional(self, cat):
        cat.waters["ch-rotsee"].pop("contentSha256")
        assert check_catalogue.check(cat, sample.REPO, require_content_checksum=False) == []

    def test_optional_fields_of_the_format_are_accepted(self, cat):
        def add(c):
            c.waters["ch-rotsee"]["countries"] = ["CH", "DE"]
            c.waters["ch-rotsee"]["elevationReference"] = "mean-water-flattened"
            c.waters["ch-rotsee"]["build"] = {"commit": "0123abc"}

        assert problems_after(cat, add) == []

    def test_many_problems_are_all_reported(self, cat):
        def damage(c):
            c.waters["ch-rotsee"]["minZoom"] = 18
            c.waters["ch-aegerisee"]["country"] = "XX1"
            c.waters["no-zzz-vatnet"]["asset"]["size"] = -1

        problems = problems_after(cat, damage)
        assert {p.split(":")[0] for p in problems} >= {"ch-rotsee", "ch-aegerisee", "no-zzz-vatnet"}


class TestSources:
    @pytest.mark.parametrize(
        "change, expected",
        [
            (lambda s: s.pop("licenseUrl"), "licenseUrl"),
            (lambda s: s.__setitem__("attribution", ""), "attribution"),
            (lambda s: s.__setitem__("url", "http://www.swisstopo.admin.ch/x"), "url"),
            (lambda s: s.__setitem__("licenseUrl", "https://"), "licenseUrl"),
            (lambda s: s.__setitem__("licenseUrl", "https://?x"), "licenseUrl"),
            (lambda s: s.__setitem__("url", "https://#top"), "url"),
            (lambda s: s.__setitem__("url", "https://a:b/"), "url"),
            (lambda s: s.__setitem__("url", "https://data.example.org/x\n"), "url"),
            (lambda s: s.__setitem__("id", "swissbathy3d\n"), "id"),
            (lambda s: s.__setitem__("id", "Swiss:Bathy"), "id"),
            (lambda s: s.__setitem__("extra", "x"), "extra"),
        ],
    )
    def test_an_incomplete_credit_is_reported(self, cat, change, expected):
        problems = problems_after(cat, lambda c: change(c.sources[0]))
        assert any(p.startswith("source") and expected in p for p in problems), problems

    @pytest.mark.parametrize(
        "url", ["https://example.org", "https://example.org:8443/a?b=c#d", "https://example.org?x=1", "https://example.org/%7Ba%7D"]
    )
    def test_a_usable_link_passes(self, cat, url):
        assert problems_after(cat, lambda c: c.sources[0].__setitem__("url", url)) == []

    def test_a_source_id_used_twice(self, cat):
        problems = problems_after(cat, lambda c: c.sources.append(copy.deepcopy(c.sources[0])))
        assert any("swissbathy3d" in p and "twice" in p for p in problems), problems

    def test_a_source_no_lake_uses(self, cat):
        def add(c):
            extra = copy.deepcopy(c.sources[0])
            extra["id"] = "nobody-uses-this"
            c.sources.append(extra)

        problems = problems_after(cat, add)
        assert any("nobody-uses-this" in p and "no lake" in p for p in problems), problems

    @pytest.mark.parametrize("value", [["swissbathy3d"], 5, None, {"a": 1}])
    def test_a_source_id_of_another_type_is_reported_without_a_crash(self, cat, value):
        problems = problems_after(cat, lambda c: c.sources[0].__setitem__("id", value))
        assert any(p.startswith("source") for p in problems), problems

    def test_sources_that_are_not_a_list(self, cat):
        cat.sources = {"id": "x"}
        assert any("sources" in p for p in check_catalogue.check(cat, sample.REPO))


class TestOutlines:
    def test_a_lake_without_an_outline(self, cat):
        problems = problems_after(cat, lambda c: c.outlines.pop("ch-rotsee"))
        assert any(p.startswith("ch-rotsee") and "no outline" in p for p in problems), problems

    def test_an_outline_without_a_lake(self, cat):
        problems = problems_after(cat, lambda c: c.waters.pop("ch-rotsee"))
        assert any(p.startswith("ch-rotsee") and "outline without a lake" in p for p in problems), problems

    @pytest.mark.parametrize(
        "change, expected",
        [
            (lambda f: f.__setitem__("id", "ch-other"), "outline id"),
            (lambda f: f.__setitem__("type", "FeatureCollection"), "not a GeoJSON Feature"),
            (lambda f: f.__setitem__("properties", {"name": "Rot See"}), "name differs from the lake's"),
            (lambda f: f["geometry"].__setitem__("type", "Polygon"), "MultiPolygon"),
            (lambda f: f["geometry"].__setitem__("coordinates", []), "no polygon"),
            (lambda f: f["geometry"]["coordinates"][0][0].pop(), "ring"),
            (lambda f: f["geometry"]["coordinates"][0].__setitem__(0, [[8.3, 47.06], [8.31, 47.07], [8.3, 47.06]]), "ring"),
            (lambda f: f["geometry"]["coordinates"][0][0][1].__setitem__(0, "8.33"), "position"),
            (lambda f: f["geometry"]["coordinates"][0][0][1].__setitem__(0, 9.5), "outside the lake's bbox"),
            (lambda f: f.__setitem__("geometry", None), "MultiPolygon"),
            (lambda f: f.__setitem__("bbox", [float("nan")]), "unknown field bbox"),
            (lambda f: f["geometry"].__setitem__("crs", "EPSG:4326"), "unknown field geometry/crs"),
            (lambda f: f["geometry"]["coordinates"][0].__setitem__(0, [[8.31, 47.07], [8.32, 47.07], [8.315, 47.07], [8.31, 47.07]]), "encloses no area"),
            (lambda f: f["geometry"]["coordinates"][0].__setitem__(0, [[8.31, 47.07]] * 4), "encloses no area"),
        ],
    )
    def test_a_bad_outline_is_reported(self, cat, change, expected):
        problems = problems_after(cat, lambda c: change(c.outlines["ch-rotsee"]))
        assert any(p.startswith("ch-rotsee") and expected in p for p in problems), problems

    def test_a_huge_coordinate_is_reported_without_a_crash(self, cat):
        def damage(c):
            c.outlines["ch-rotsee"]["geometry"]["coordinates"][0][0][1][0] = 10**400

        problems = problems_after(cat, damage)
        assert any(p.startswith("ch-rotsee") and "outside the lake's bbox" in p for p in problems), problems

    def test_a_coordinate_off_the_globe_is_reported_when_the_bbox_is_no_help(self, cat):
        def damage(c):
            c.waters["ch-rotsee"]["bbox"] = "none"
            c.outlines["ch-rotsee"]["geometry"]["coordinates"][0][0][1][0] = 10**400

        problems = problems_after(cat, damage)
        assert any(p.startswith("ch-rotsee") and "off the globe" in p for p in problems), problems

    def test_an_outline_with_a_value_that_is_not_json_is_reported(self, cat):
        def damage(c):
            c.outlines["ch-rotsee"]["geometry"]["coordinates"][0][0][1][0] = float("nan")

        problems = problems_after(cat, damage)
        assert any(p.startswith("ch-rotsee") and "position" in p for p in problems), problems

    def test_an_outline_may_leave_the_bbox_by_a_rounding_step(self, cat):
        def nudge(c):
            ring = c.outlines["ch-rotsee"]["geometry"]["coordinates"][0][0]
            ring[1][0] += 0.0001

        assert problems_after(cat, nudge) == []


class TestSizes:
    """The app reads no more than a fixed number of bytes of each file."""

    @pytest.mark.parametrize("name", ["manifest.json", "outlines.geojson"])
    def test_a_file_the_app_would_refuse_is_reported(self, cat, monkeypatch, name):
        built = catalogue.build_release(cat, check_catalogue.PLACEHOLDER_TAG, sample.REPO)
        sizes = {
            "manifest.json": len(catalogue.manifest_bytes(catalogue.schema0(built.manifest))),
            "outlines.geojson": len(built.outlines_bytes),
        }
        assert sizes["manifest.json"] > sizes["outlines.geojson"]
        monkeypatch.setattr(check_catalogue, "APP_MAX_BYTES", sizes[name])
        assert not any(p.startswith(name) for p in check_catalogue.check(cat, sample.REPO)), "at the limit it still fits"
        monkeypatch.setattr(check_catalogue, "APP_MAX_BYTES", sizes[name] - 1)
        assert any(p.startswith(name) and "the app reads" in p for p in check_catalogue.check(cat, sample.REPO))

    def test_the_limit_is_the_apps(self):
        assert check_catalogue.APP_MAX_BYTES == 32 * 1024 * 1024


class FakeGitHub:
    """Stands in for the release API: tag -> release, as GitHub.release gives it."""

    def __init__(self, cat):
        self.releases: dict[str, dict] = {}
        self.asked: list[str] = []
        for entry in cat.waters.values():
            _, tag, name = catalogue.parse_asset_url(entry["asset"]["url"])
            release = self.releases.setdefault(tag, {"tag_name": tag, "draft": False, "prerelease": True, "assets": {}})
            release["assets"][name] = {"size": entry["asset"]["size"], "digest": f"sha256:{entry['asset']['sha256']}"}

    def release(self, tag):
        self.asked.append(tag)
        return self.releases.get(tag)


class TestPublished:
    def test_archives_that_match_the_release_api_pass(self, cat):
        github = FakeGitHub(cat)
        assert check_catalogue.check_published(cat, github, sample.REPO) == []
        assert sorted(github.asked) == ["v0", "v0-c"], "each store is asked for once"

    @pytest.mark.parametrize(
        "change, expected",
        [
            (lambda g: g.releases.pop("v0"), "store v0: no such release"),
            (lambda g: g.releases["v0"].__setitem__("draft", True), "store v0: is a draft"),
            (lambda g: g.releases["v0"].__setitem__("prerelease", False), "store v0: is not a pre-release"),
            (lambda g: g.releases["v0"]["assets"].pop("ch-rotsee-r3.pmtiles"), "ch-rotsee: ch-rotsee-r3.pmtiles is not in store v0"),
            (lambda g: g.releases["v0"]["assets"]["ch-rotsee-r3.pmtiles"].__setitem__("size", 1), "ch-rotsee: size"),
            (lambda g: g.releases["v0"]["assets"]["ch-rotsee-r3.pmtiles"].__setitem__("digest", "sha256:" + "0" * 64), "ch-rotsee: sha256"),
            (lambda g: g.releases["v0"]["assets"]["ch-rotsee-r3.pmtiles"].__setitem__("digest", None), "ch-rotsee: GitHub reports no checksum"),
        ],
    )
    def test_what_does_not_match_is_reported(self, cat, change, expected):
        github = FakeGitHub(cat)
        change(github)
        problems = check_catalogue.check_published(cat, github, sample.REPO)
        assert any(expected in p for p in problems), problems

    def test_a_missing_store_is_reported_once_not_per_lake(self, cat):
        github = FakeGitHub(cat)
        github.releases.pop("v0")
        problems = check_catalogue.check_published(cat, github, sample.REPO)
        assert len(problems) == 1


class TestCommand:
    def write(self, cat, root):
        for entry in cat.waters.values():
            catalogue.write_water(root, entry)

    def test_a_good_catalogue_passes(self, cat, tmp_path, capsys):
        self.write(cat, tmp_path)
        assert check_catalogue.run(["--catalogue", str(tmp_path)]) == 0
        assert "3 lakes, 3 sources: no problems" in capsys.readouterr().out

    def test_a_bad_one_fails_and_lists_the_problems(self, cat, tmp_path, capsys):
        cat.waters["ch-rotsee"]["minZoom"] = 18
        self.write(cat, tmp_path)
        assert check_catalogue.run(["--catalogue", str(tmp_path)]) == 1
        out = capsys.readouterr().out
        assert "ch-rotsee: minZoom is above maxZoom" in out and "1 problem" in out

    def test_the_network_flag_asks_the_release_api(self, cat, tmp_path, capsys):
        self.write(cat, tmp_path)
        github = FakeGitHub(cat)
        github.releases["v0"]["assets"].pop("ch-rotsee-r3.pmtiles")
        assert check_catalogue.run(["--catalogue", str(tmp_path), "--network"], github=github) == 1
        assert "is not in store v0" in capsys.readouterr().out

    def test_without_the_flag_nothing_is_asked(self, cat, tmp_path):
        self.write(cat, tmp_path)
        github = FakeGitHub(cat)
        assert check_catalogue.run(["--catalogue", str(tmp_path)], github=github) == 0
        assert github.asked == []

    def test_an_unreadable_catalogue_fails_cleanly(self, tmp_path, capsys):
        assert check_catalogue.run(["--catalogue", str(tmp_path / "nothing")]) == 1
        assert "sources.json" in capsys.readouterr().out

    @pytest.mark.parametrize("command", ["check", "assemble"])
    def test_a_character_the_output_cannot_hold_does_not_hide_the_problem(self, cat, tmp_path, monkeypatch, command):
        cat.waters["ch-rotsee"]["country"] = "\u0141\u00f3d\u017a"
        self.write(cat, tmp_path)
        out = io.TextIOWrapper(io.BytesIO(), encoding="cp1252")  # output to a file on Windows
        monkeypatch.setattr(sys, "stdout", out)
        if command == "check":
            code = check_catalogue.run(["--catalogue", str(tmp_path)])
        else:
            code = assemble.run(["--release", "2026.12.28", "--catalogue", str(tmp_path), "--out", str(tmp_path / "out")])
        out.flush()
        text = out.buffer.getvalue().decode("cp1252")
        assert code == 1 and "ch-rotsee: country" in text and "\\u0141" in text

    def test_a_file_named_differently_from_its_id(self, cat, tmp_path, capsys):
        self.write(cat, tmp_path)
        path = catalogue.water_path(tmp_path, "ch-rotsee")
        entry = json.loads(path.read_text("utf-8"))
        entry["id"] = "ch-rotsee-two"
        path.write_text(json.dumps(entry), "utf-8")
        assert check_catalogue.run(["--catalogue", str(tmp_path)]) == 1
        assert "file is named ch-rotsee" in capsys.readouterr().out
