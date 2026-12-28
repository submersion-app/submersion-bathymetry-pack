"""Reading releases through the GitHub CLI, with the CLI replaced by a stand-in."""

from __future__ import annotations

import json

import pytest

import github_releases
from github_releases import GitHub, GitHubError


class FakeGh:
    """Answers gh commands from a table and records what was asked."""

    def __init__(self, answers: dict[tuple[str, ...], tuple[int, str, str]] | None = None):
        self.answers = answers or {}
        self.calls: list[list[str]] = []

    def __call__(self, args: list[str]) -> tuple[int, str, str]:
        self.calls.append(args)
        for prefix, answer in self.answers.items():
            if tuple(args[: len(prefix)]) == prefix:
                return answer
        return 1, "", f"unexpected gh call: {args}"


VIEW = {
    "tagName": "v0",
    "isDraft": False,
    "isPrerelease": True,
    "assets": [
        {"name": "ch-rotsee-r3.pmtiles", "size": 5166942, "digest": "sha256:" + "c" * 64, "apiUrl": "https://api.github.com/x/1"},
        {"name": "manifest.json", "size": 10, "digest": None, "apiUrl": "https://api.github.com/x/2"},
    ],
}


class TestRelease:
    def test_it_asks_gh_for_the_release_and_its_assets(self):
        gh = FakeGh({("release", "view", "v0"): (0, json.dumps(VIEW), "")})
        release = GitHub("owner/pack", run=gh).release("v0")
        assert gh.calls == [["release", "view", "v0", "--repo", "owner/pack", "--json", "tagName,isDraft,isPrerelease,assets"]]
        assert release == {
            "tag_name": "v0",
            "draft": False,
            "prerelease": True,
            "assets": {
                "ch-rotsee-r3.pmtiles": {"size": 5166942, "digest": "sha256:" + "c" * 64},
                "manifest.json": {"size": 10, "digest": None},
            },
        }

    def test_a_release_that_does_not_exist_is_none(self):
        gh = FakeGh({("release", "view"): (1, "", "release not found\n")})
        assert GitHub("owner/pack", run=gh).release("v9") is None

    def test_any_other_failure_stops_with_what_gh_said(self):
        gh = FakeGh({("release", "view"): (1, "", "HTTP 401: Bad credentials\n")})
        with pytest.raises(GitHubError, match="Bad credentials"):
            GitHub("owner/pack", run=gh).release("v0")

    def test_an_answer_that_is_not_json_stops(self):
        gh = FakeGh({("release", "view"): (0, "<html>", "")})
        with pytest.raises(GitHubError, match="gh release view"):
            GitHub("owner/pack", run=gh).release("v0")


def test_a_missing_gh_is_explained(monkeypatch):
    def no_gh(*args, **kwargs):
        raise FileNotFoundError("gh")

    monkeypatch.setattr(github_releases.subprocess, "run", no_gh)
    with pytest.raises(GitHubError, match="GitHub CLI"):
        GitHub("owner/pack").release("v0")
