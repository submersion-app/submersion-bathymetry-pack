"""Reading releases through the GitHub CLI, with the CLI replaced by a stand-in."""

from __future__ import annotations

import json
import subprocess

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


class TestReleases:
    def test_every_release_is_listed_drafts_included(self):
        listed = [
            {"tagName": "2026.12.28", "isDraft": False, "isPrerelease": False, "isLatest": True},
            {"tagName": "v0", "isDraft": False, "isPrerelease": True, "isLatest": False},
            {"tagName": "2026.12.29", "isDraft": True, "isPrerelease": False, "isLatest": False},
        ]
        gh = FakeGh({("release", "list"): (0, json.dumps(listed), "")})
        assert GitHub("owner/pack", run=gh).releases() == [
            {"tag_name": "2026.12.28", "draft": False, "prerelease": False, "latest": True},
            {"tag_name": "v0", "draft": False, "prerelease": True, "latest": False},
            {"tag_name": "2026.12.29", "draft": True, "prerelease": False, "latest": False},
        ]
        assert gh.calls == [
            ["release", "list", "--repo", "owner/pack", "--limit", "10000", "--json", "tagName,isDraft,isPrerelease,isLatest"]
        ]


class TestTagNames:
    def test_git_tags_that_start_with_a_prefix(self):
        gh = FakeGh({("api",): (0, "refs/tags/2026.12.28\nrefs/tags/2026.12.28.2\n", "")})
        assert GitHub("owner/pack", run=gh).tag_names("2026.12.28") == ["2026.12.28", "2026.12.28.2"]
        assert gh.calls == [["api", "--paginate", "repos/owner/pack/git/matching-refs/tags/2026.12.28", "--jq", ".[].ref"]]

    def test_none(self):
        gh = FakeGh({("api",): (0, "", "")})
        assert GitHub("owner/pack", run=gh).tag_names("2026.12.28") == []


class TestRunGh:
    def test_a_call_that_hangs_is_an_error(self, monkeypatch):
        def hangs(args, timeout=None, **options):
            assert timeout, "without a limit the job would be ended without a word"
            raise subprocess.TimeoutExpired(args, timeout)

        monkeypatch.setattr(github_releases.subprocess, "run", hangs)
        with pytest.raises(GitHubError, match="gh release upload v0 .*did not finish"):
            github_releases.run_gh(["release", "upload", "v0", "manifest.json"])


class TestIsAncestor:
    @pytest.mark.parametrize("status, expected", [("ahead", True), ("identical", True), ("behind", False), ("diverged", False)])
    def test_whether_a_commit_holds_a_release(self, status, expected):
        gh = FakeGh({("api",): (0, status + "\n", "")})
        assert GitHub("owner/pack", run=gh).is_ancestor("2026.12.28", "abc123") is expected
        assert gh.calls == [["api", "repos/owner/pack/compare/2026.12.28...abc123?per_page=1", "--jq", ".status"]]

    def test_an_answer_that_says_neither_stops(self):
        gh = FakeGh({("api",): (0, "null\n", "")})
        with pytest.raises(GitHubError, match="2026.12.28"):
            GitHub("owner/pack", run=gh).is_ancestor("2026.12.28", "abc123")


class TestDownload:
    def test_one_asset_is_fetched_into_a_folder(self, tmp_path):
        def gh(args):
            (tmp_path / "manifest.json").write_text("{}", "utf-8")
            return 0, "", ""

        calls = FakeGh()
        calls.answers[("release", "download")] = (0, "", "")
        github = GitHub("owner/pack", run=lambda args: (calls(args), gh(args))[1])
        assert github.download("2026.12.28", "manifest.json", tmp_path) == tmp_path / "manifest.json"
        assert calls.calls == [
            ["release", "download", "2026.12.28", "--repo", "owner/pack", "--pattern", "manifest.json", "--dir", str(tmp_path), "--clobber"]
        ]

    def test_an_asset_that_did_not_arrive_stops(self, tmp_path):
        gh = FakeGh({("release", "download"): (0, "", "")})
        with pytest.raises(GitHubError, match="manifest.json"):
            GitHub("owner/pack", run=gh).download("2026.12.28", "manifest.json", tmp_path)


class TestWrites:
    """What the three calls that change GitHub send to gh. They run only in
    the Release workflow; here gh is a stand-in."""

    def test_a_draft_is_created_with_its_files(self, tmp_path):
        gh = FakeGh({("release", "create"): (0, "https://github.com/owner/pack/releases/tag/untagged-1", "")})
        files = [tmp_path / "manifest.json", tmp_path / "outlines.geojson"]
        GitHub("owner/pack", run=gh).create_draft("2026.12.28", "Lake pack 2026.12.28", tmp_path / "notes.md", "abc123", files)
        assert gh.calls == [
            [
                "release", "create", "2026.12.28", "--repo", "owner/pack", "--draft",
                "--title", "Lake pack 2026.12.28", "--notes-file", str(tmp_path / "notes.md"),
                "--target", "abc123", str(files[0]), str(files[1]),
            ]
        ]

    def test_without_a_target_gh_uses_the_default_branch(self, tmp_path):
        gh = FakeGh({("release", "create"): (0, "", "")})
        GitHub("owner/pack", run=gh).create_draft("2026.12.28", "t", tmp_path / "notes.md", None, [])
        assert "--target" not in gh.calls[0]

    def test_publishing_makes_it_a_full_release_marked_latest(self):
        gh = FakeGh({("release", "edit"): (0, "", "")})
        GitHub("owner/pack", run=gh).publish("2026.12.28")
        assert gh.calls == [
            ["release", "edit", "2026.12.28", "--repo", "owner/pack", "--draft=false", "--prerelease=false", "--latest"]
        ]

    def test_an_asset_is_replaced_under_its_name(self, tmp_path):
        gh = FakeGh({("release", "upload"): (0, "", "")})
        GitHub("owner/pack", run=gh).upload_replacing("v0", tmp_path / "manifest.json")
        assert gh.calls == [["release", "upload", "v0", str(tmp_path / "manifest.json"), "--repo", "owner/pack", "--clobber"]]

    def test_a_failure_stops_with_what_gh_said(self):
        gh = FakeGh({("release", "edit"): (1, "", "HTTP 403: Resource not accessible by integration")})
        with pytest.raises(GitHubError, match="Resource not accessible"):
            GitHub("owner/pack", run=gh).publish("2026.12.28")


def test_a_missing_gh_is_explained(monkeypatch):
    def no_gh(*args, **kwargs):
        raise FileNotFoundError("gh")

    monkeypatch.setattr(github_releases.subprocess, "run", no_gh)
    with pytest.raises(GitHubError, match="GitHub CLI"):
        GitHub("owner/pack").release("v0")
