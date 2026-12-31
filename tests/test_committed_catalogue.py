"""The catalogue that is committed, checked as CI checks it (no network)."""

from __future__ import annotations

import catalogue
import check_catalogue


def test_the_committed_catalogue_has_no_problems():
    assert check_catalogue.check(catalogue.load()) == []


def test_it_assembles_to_the_same_bytes_every_time():
    one = catalogue.build_release(catalogue.load(), "2000.01.01")
    two = catalogue.build_release(catalogue.load(), "2000.01.01")
    assert (one.manifest_bytes, one.outlines_bytes) == (two.manifest_bytes, two.outlines_bytes)
    assert one.manifest["waters"] == sorted(one.manifest["waters"], key=lambda w: w["id"])


def test_the_large_border_lakes_list_every_country_they_lie_in():
    waters = catalogue.load().waters
    assert waters["ch-bodensee"].get("countries") == ["CH", "DE", "AT"]
    assert waters["ch-lacleman"].get("countries") == ["CH", "FR"]
    assert waters["ch-lagomaggiore"].get("countries") == ["CH", "IT"]


def test_a_lake_whose_survey_stops_short_of_the_border_lists_both_sides():
    waters = catalogue.load().waters
    assert waters["fi-immalanjarvi-041921001000"].get("countries") == ["FI", "RU"]
    assert waters["fi-simpelejarvi-030211003000"].get("countries") == ["FI", "RU"]
