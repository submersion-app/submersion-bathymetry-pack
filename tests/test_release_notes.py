"""Release notes: what changed since the previous dated release."""

from __future__ import annotations

import copy

import pytest

import catalogue
import release_notes
import sample


def manifest(tmp_path, tag="2026.12.28", change=None) -> dict:
    cat = sample.checked_into(tmp_path / tag)
    if change:
        change(cat)
    return catalogue.build_release(cat, tag, sample.REPO).manifest


class TestFirstRelease:
    def test_it_says_so_and_gives_the_totals(self, tmp_path):
        notes = release_notes.write(None, manifest(tmp_path))
        assert "first dated release" in notes
        assert "3 lakes in 2 countries, from 3 sources" in notes
        assert "| CH | 2 |" in notes and "| NO | 1 |" in notes

    def test_every_credit_is_repeated_with_both_links(self, tmp_path):
        notes = release_notes.write(None, manifest(tmp_path))
        for source in sample.SOURCES:
            assert source["name"] in notes
            assert source["attribution"] in notes
            assert f"]({source['licenseUrl']})" in notes
            assert f"]({source['url']})" in notes

    def test_it_says_where_the_app_reads_the_manifest(self, tmp_path):
        assert "releases/latest/download/manifest.json" in release_notes.write(None, manifest(tmp_path))

    def test_it_does_not_claim_that_no_lake_changed(self, tmp_path):
        assert "unchanged" not in release_notes.write(None, manifest(tmp_path))

    def test_the_total_size_is_given(self, tmp_path):
        # 2000 + 16131349 + 5166942 bytes
        assert "21.3 MB" in release_notes.write(None, manifest(tmp_path))


class TestChanges:
    def test_an_added_lake_is_listed_under_its_country(self, tmp_path):
        current = manifest(tmp_path)
        previous = copy.deepcopy(current)
        previous["release"] = "2026.12.20"
        previous["waters"] = [w for w in previous["waters"] if w["id"] != "no-zzz-vatnet"]
        notes = release_notes.write(previous, current)
        assert "Changes since 2026.12.20" in notes
        assert "### Added (1)" in notes and "**NO**: Zzz-vatnet" in notes
        assert "### Removed" not in notes and "### Updated" not in notes

    def test_a_new_archive_is_an_update(self, tmp_path):
        current = manifest(tmp_path)
        previous = copy.deepcopy(current)
        previous["waters"][1]["asset"] = {"url": f"{sample.BASE}/v0/ch-rotsee-r2.pmtiles", "size": 5, "sha256": "9" * 64}
        notes = release_notes.write(previous, current)
        assert "### Updated (1)" in notes and "**CH**: Rotsee" in notes
        assert "### Added" not in notes

    def test_a_changed_entry_with_the_same_archive_is_a_change_of_details(self, tmp_path):
        current = manifest(tmp_path)
        previous = copy.deepcopy(current)
        previous["waters"][1]["waterLevelM"] = 400.0
        notes = release_notes.write(previous, current)
        assert "### Details changed (1)" in notes and "Rotsee" in notes
        assert "### Updated" not in notes

    def test_a_removed_lake_is_listed_with_the_name_it_had(self, tmp_path):
        current = manifest(tmp_path)
        previous = copy.deepcopy(current)
        previous["waters"].append(dict(previous["waters"][0], id="ch-gone", name="Gone Lake"))
        notes = release_notes.write(previous, current)
        assert "### Removed (1)" in notes and "**CH**: Gone Lake" in notes

    def test_new_changed_and_dropped_sources_are_named(self, tmp_path):
        current = manifest(tmp_path)
        previous = copy.deepcopy(current)
        previous["sources"] = [s for s in previous["sources"] if s["id"] != "nve-dybdekart"]
        previous["sources"][0]["attribution"] = "(c) swisstopo"
        previous["sources"].append(dict(previous["sources"][0], id="old-source", name="Old Source"))
        notes = release_notes.write(previous, current)
        assert "### New sources" in notes and "NVE Dybdekart" in notes.split("### New sources")[1].split("###")[0]
        assert "### Sources with a changed credit" in notes and "swissBATHY3D" in notes.split("changed credit")[1].split("###")[0]
        assert "### Sources no longer used" in notes and "Old Source" in notes

    def test_no_change_is_said_plainly(self, tmp_path):
        current = manifest(tmp_path)
        assert "No lake, outline or source changed" in release_notes.write(copy.deepcopy(current), current)

    def test_a_long_list_is_cut_and_counted(self, tmp_path):
        current = manifest(tmp_path)
        current["waters"] = [dict(current["waters"][0], id=f"ch-lake-{n:03d}", name=f"Lake {n:03d}") for n in range(120)]
        previous = copy.deepcopy(current)
        previous["waters"] = []
        notes = release_notes.write(previous, current)
        assert "### Added (120)" in notes
        assert "Lake 000" in notes and "Lake 119" not in notes
        assert "and 80 more" in notes

    def test_notes_stay_below_what_a_release_body_may_hold(self, tmp_path):
        current = manifest(tmp_path)
        waters = []
        for country in ("ch", "no", "de", "fi", "fr", "gb", "at", "pt"):
            waters += [
                dict(current["waters"][0], id=f"{country}-lake-{n}", country=country.upper(), name="A rather long lake name " * 3 + str(n))
                for n in range(2000)
            ]
        current["waters"] = waters
        previous = copy.deepcopy(current)
        previous["waters"] = []
        assert len(release_notes.write(previous, current)) < 125000

    def test_more_countries_shorten_the_lists_and_keep_the_counts(self, tmp_path):
        current = manifest(tmp_path)
        water = current["waters"][0]
        countries = [a + b for a in "abcdefghij" for b in "abcdefghij"]
        current["waters"] = [
            dict(water, id=f"{country}-lake-{n}", country=country.upper(), name=f"A lake with a longer name {n:03d}")
            for country in countries
            for n in range(100)
        ]
        previous = copy.deepcopy(current)
        previous["waters"] = []
        notes = release_notes.write(previous, current)
        assert len(notes) < 125000
        assert "### Added (10,000)" in notes and "- **JJ**: " in notes
        assert all(source["attribution"] in notes for source in sample.SOURCES)

    @pytest.mark.parametrize("first", [True, False])
    def test_credits_that_do_not_fit_are_linked(self, tmp_path, first):
        current = manifest(tmp_path)
        water, source = current["waters"][0], current["sources"][0]
        current["sources"] = [dict(source, id=f"s-{n}", name=f"Source {n:03d}", attribution="A credit " * 20) for n in range(450)]
        current["waters"] = [dict(water, id=f"ch-lake-{n}", name=f"Lake {n:03d}", sourceId=f"s-{n}") for n in range(450)]
        previous = None if first else dict(copy.deepcopy(current), waters=[], sources=[])
        notes = release_notes.write(previous, current)
        assert len(notes) < 125000
        tag = current["release"]
        assert f"/blob/{tag}/catalogue/sources.json" in notes
        assert f"/releases/download/{tag}/manifest.json" in notes
        assert "450 sources" in notes

    def test_credits_that_fit_are_written_out(self, tmp_path):
        assert "sources.json" not in release_notes.write(None, manifest(tmp_path))


class TestChanged:
    def test_equal_content_is_no_change(self, tmp_path):
        current = manifest(tmp_path)
        previous = copy.deepcopy(current)
        previous.update(release="2026.12.20", generated="2026-12-20")
        previous["outlines"] = dict(previous["outlines"], url="https://example.org/outlines.geojson")
        assert not release_notes.changed(previous, current)

    def test_the_order_of_the_sources_is_no_change(self, tmp_path):
        current = manifest(tmp_path)
        previous = copy.deepcopy(current)
        previous["sources"].reverse()
        assert not release_notes.changed(previous, current)

    def test_a_corrected_outline_is_a_change(self, tmp_path):
        current = manifest(tmp_path)
        previous = copy.deepcopy(current)
        previous["release"] = "2026.12.20"
        previous["outlines"]["sha256"] = "0" * 64
        assert release_notes.changed(previous, current)
        notes = release_notes.write(previous, current)
        assert "### Outlines" in notes and "No lake" not in notes

    def test_any_lake_or_source_difference_is_a_change(self, tmp_path):
        current = manifest(tmp_path)
        previous = copy.deepcopy(current)
        previous["waters"][0]["name"] = "Other"
        assert release_notes.changed(previous, current)
        previous = copy.deepcopy(current)
        previous["sources"][0]["license"] = "Other"
        assert release_notes.changed(previous, current)

    def test_the_first_release_is_a_change(self, tmp_path):
        assert release_notes.changed(None, manifest(tmp_path))
