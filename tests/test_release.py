"""The release script, against a stand-in for GitHub. Nothing here reaches
the network, and nothing can publish: the stand-in only keeps notes."""

from __future__ import annotations

import copy
import datetime
import hashlib
import io
import json
import sys
from pathlib import Path

import pytest

import catalogue
import release
import sample
from github_releases import GitHubError

TODAY = datetime.date(2026, 12, 28)
IN_ACTIONS = {"GITHUB_ACTIONS": "true"}


def digest(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


class FakeGitHub:
    """Releases kept in memory, with the methods of github_releases.GitHub.
    Every call that would change GitHub is noted in `writes`."""

    def __init__(self, cat: catalogue.Catalogue):
        self.state: dict[str, dict] = {}
        self.files: dict[tuple[str, str], bytes] = {}
        self.writes: list[tuple] = []
        self.fail_uploads = 0
        self.spoil_draft = False
        self.keep_latest = False
        self.draft_digests = True
        self.latest_lag = 0
        self.mirror_digests = True
        self.failing_reads = 0
        self.publish_loses_answer = False
        self.failing_lists_after_publish = 0
        self.published = False
        self.before: dict | None = None  # what a look sees that is a step behind
        self.git_tags: list[str] = []
        self.compared: list[tuple[str, str]] = []
        self.holds_previous = True
        self.upload_loses_answer = 0
        self.stale_looks = 0
        self.fail_draft = False
        for entry in cat.waters.values():
            _, tag, name = catalogue.parse_asset_url(entry["asset"]["url"])
            store = self.state.setdefault(tag, self._new(tag, draft=False, prerelease=True))
            store["assets"][name] = {"size": entry["asset"]["size"], "digest": f"sha256:{entry['asset']['sha256']}"}
        self._put("v0", "manifest.json", json.dumps(sample.manifest()).encode("utf-8"))

    @staticmethod
    def _new(tag, draft, prerelease):
        return {"tag_name": tag, "draft": draft, "prerelease": prerelease, "latest": False, "assets": {}}

    def _put(self, tag: str, name: str, data: bytes) -> None:
        self.files[(tag, name)] = data
        self.state[tag]["assets"][name] = {"size": len(data), "digest": digest(data)}

    # reads
    def releases(self):
        if self.published and self.failing_lists_after_publish:
            self.failing_lists_after_publish -= 1
            raise GitHubError("HTTP 502: Bad Gateway")
        listed = [{k: r[k] for k in ("tag_name", "draft", "prerelease", "latest")} for r in self.state.values()]
        if self.latest_lag:
            self.latest_lag -= 1
            for found in listed:
                found["latest"] = False
        return listed

    def tag_names(self, prefix):
        return [t for t in self.git_tags if t.startswith(prefix)]

    def is_ancestor(self, older, newer):
        self.compared.append((older, newer))
        return self.holds_previous

    def release(self, tag):
        if self.failing_reads:
            self.failing_reads -= 1
            raise GitHubError("HTTP 502: Bad Gateway")
        if self.stale_looks and self.before is not None:
            self.stale_looks -= 1
            return copy.deepcopy(self.before)
        found = self.state.get(tag)
        return None if found is None else {**found, "assets": {k: dict(v) for k, v in found["assets"].items()}}

    def download(self, tag, name, folder):
        if (tag, name) not in self.files:
            raise GitHubError("gh release download failed: no assets match the file pattern")
        target = Path(folder) / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(self.files[(tag, name)])
        return target

    # writes
    def create_draft(self, tag, title, notes_file, target, files):
        self.writes.append(("create_draft", tag, title, target, [Path(f).name for f in files]))
        if self.fail_draft:
            raise GitHubError("gh release create failed: HTTP 502: Bad Gateway")
        self.state[tag] = self._new(tag, draft=True, prerelease=False)
        self.notes = Path(notes_file).read_text("utf-8")
        for path in files:
            data = Path(path).read_bytes()
            self._put(tag, Path(path).name, data + (b" " if self.spoil_draft else b""))
            if not self.draft_digests:
                self.state[tag]["assets"][Path(path).name]["digest"] = None

    def publish(self, tag):
        self.writes.append(("publish", tag))
        self.state[tag]["draft"] = False
        self.published = True
        if not self.keep_latest:
            for found in self.state.values():
                found["latest"] = found["tag_name"] == tag
        if self.publish_loses_answer:
            raise GitHubError("HTTP 502: Bad Gateway")

    def upload_replacing(self, tag, path):
        self.writes.append(("upload_replacing", tag, Path(path).name))
        self.before = copy.deepcopy(self.state[tag])
        if self.fail_uploads:
            self.fail_uploads -= 1
            self.state[tag]["assets"].pop(Path(path).name, None)  # as gh does: deleted, then the upload fails
            self.files.pop((tag, Path(path).name), None)
            raise GitHubError("upload failed: connection reset")
        self._put(tag, Path(path).name, Path(path).read_bytes())
        if not self.mirror_digests:
            self.state[tag]["assets"][Path(path).name]["digest"] = None
        if self.upload_loses_answer:
            self.upload_loses_answer -= 1
            raise GitHubError("HTTP 502: Bad Gateway")

    def add_dated(self, tag: str, manifest: dict, latest=True, draft=False) -> None:
        self.state[tag] = self._new(tag, draft=draft, prerelease=False)
        self.state[tag]["latest"] = latest
        self._put(tag, "manifest.json", json.dumps(manifest, ensure_ascii=False).encode("utf-8"))


@pytest.fixture
def root(tmp_path):
    sample.checked_into(tmp_path / "catalogue")
    return tmp_path / "catalogue"


@pytest.fixture
def github(root):
    return FakeGitHub(catalogue.load(root))


def run(root, github, tmp_path, *extra, environ=IN_ACTIONS, today=TODAY) -> int:
    args = ["--catalogue", str(root), "--repo", sample.REPO, "--out", str(tmp_path / "out"), "--target", "abc123", *extra]
    return release.run(args, github=github, today=today, environ=environ, sleep=lambda seconds: None)


class TestNextTag:
    @pytest.mark.parametrize(
        "existing, expected",
        [
            ([], "2026.12.28"),
            (["v0", "v0-b", "store-2026.12.28-x", "2026.12.27", "2026.12.27.2"], "2026.12.28"),
            (["2026.12.28"], "2026.12.28.2"),
            (["2026.12.28", "2026.12.28.2", "2026.12.28.3"], "2026.12.28.4"),
            (["2026.12.28.9", "2026.12.28.10"], "2026.12.28.11"),
            (["2026.12.28.2"], "2026.12.28.3"),
        ],
    )
    def test_the_date_then_a_number_within_the_day(self, existing, expected):
        assert release.next_tag(TODAY, existing) == expected

    def test_the_newest_dated_release_is_found_by_date_then_number(self):
        tags = ["2026.12.28.10", "2026.12.28.9", "2026.12.28", "2026.11.30.3", "v0", "store-2027.01.01-x"]
        assert release.newest_dated(tags) == "2026.12.28.10"
        assert release.newest_dated(["v0"]) is None


class TestFirstRelease:
    def test_it_drafts_publishes_as_latest_then_mirrors(self, root, github, tmp_path, capsys):
        assert run(root, github, tmp_path) == 0
        assert github.writes == [
            ("create_draft", "2026.12.28", "Lake pack 2026.12.28", "abc123", ["manifest.json", "outlines.geojson"]),
            ("publish", "2026.12.28"),
            ("upload_replacing", "v0", "manifest.json"),
        ]
        published = github.state["2026.12.28"]
        assert (published["draft"], published["prerelease"], published["latest"]) == (False, False, True)
        assert "2026.12.28" in capsys.readouterr().out

    def test_the_release_holds_the_schema_1_manifest_and_the_outlines(self, root, github, tmp_path):
        run(root, github, tmp_path)
        manifest = json.loads(github.files[("2026.12.28", "manifest.json")])
        assert manifest["schemaVersion"] == 1 and manifest["release"] == "2026.12.28"
        assert "prototype" not in manifest
        outlines = github.files[("2026.12.28", "outlines.geojson")]
        assert manifest["outlines"]["sha256"] == hashlib.sha256(outlines).hexdigest()
        assert manifest["outlines"]["url"] == f"{sample.BASE}/2026.12.28/outlines.geojson"

    def test_the_mirror_is_the_same_manifest_in_schema_0_form(self, root, github, tmp_path):
        run(root, github, tmp_path)
        mirror = json.loads(github.files[("v0", "manifest.json")])
        manifest = json.loads(github.files[("2026.12.28", "manifest.json")])
        assert mirror["schemaVersion"] == 0 and mirror["prototype"] is True
        assert {k: v for k, v in mirror.items() if k not in ("schemaVersion", "prototype")} == {
            k: v for k, v in manifest.items() if k != "schemaVersion"
        }

    def test_the_notes_are_the_first_release_notes(self, root, github, tmp_path):
        run(root, github, tmp_path)
        assert "first dated release" in github.notes
        assert (tmp_path / "out" / "notes.md").read_text("utf-8") == github.notes

    def test_the_mirror_can_be_switched_off(self, root, github, tmp_path):
        before = github.files[("v0", "manifest.json")]
        assert run(root, github, tmp_path, "--no-mirror") == 0
        assert [w[0] for w in github.writes] == ["create_draft", "publish"]
        assert github.files[("v0", "manifest.json")] == before

    def test_the_workflow_summary_gets_the_outcome(self, root, github, tmp_path):
        summary = tmp_path / "summary.md"
        run(root, github, tmp_path, environ={**IN_ACTIONS, "GITHUB_STEP_SUMMARY": str(summary)})
        text = summary.read_text("utf-8")
        assert "2026.12.28" in text and "Latest" in text and "v0/manifest.json" in text


class TestLaterReleases:
    def previous(self, root, github, tag="2026.12.20", **kwargs):
        cat = catalogue.load(root)
        cat.waters.pop("no-zzz-vatnet")
        cat.outlines.pop("no-zzz-vatnet")
        github.add_dated(tag, catalogue.build_release(cat, tag, sample.REPO).manifest, **kwargs)

    def test_the_notes_compare_with_the_previous_dated_release(self, root, github, tmp_path):
        self.previous(root, github)
        assert run(root, github, tmp_path) == 0
        assert "Changes since 2026.12.20" in github.notes and "Zzz-vatnet" in github.notes
        assert github.state["2026.12.20"]["latest"] is False

    def test_a_second_release_on_one_day_gets_a_number(self, root, github, tmp_path):
        self.previous(root, github, tag="2026.12.28")
        assert run(root, github, tmp_path) == 0
        assert github.writes[0][1] == "2026.12.28.2"
        assert json.loads(github.files[("2026.12.28.2", "manifest.json")])["generated"] == "2026-12-28"

    def test_a_git_tag_without_a_release_keeps_its_name_too(self, root, github, tmp_path):
        # Left behind when a release was deleted: GitHub would reuse the tag and ignore the commit asked for.
        github.git_tags = ["2026.12.28", "2026.12.27"]
        assert run(root, github, tmp_path) == 0
        assert github.writes[0][1] == "2026.12.28.2"

    def test_a_corrected_outline_alone_is_a_release(self, root, github, tmp_path):
        github.add_dated("2026.12.20", catalogue.build_release(catalogue.load(root), "2026.12.20", sample.REPO).manifest)
        cat = catalogue.load(root)
        cat.outlines["ch-rotsee"]["geometry"]["coordinates"][0][0][1][0] -= 0.001
        catalogue.write_outline(root, cat.outlines["ch-rotsee"])
        assert run(root, github, tmp_path) == 0
        assert "outline" in github.notes.split("Changes since")[1].split("## Lakes by country")[0]

    def test_a_draft_left_behind_keeps_its_tag(self, root, github, tmp_path):
        self.previous(root, github, tag="2026.12.28", latest=False, draft=True)
        assert run(root, github, tmp_path) == 0
        assert github.writes[0][1] == "2026.12.28.2"
        assert "first dated release" in github.notes, "a draft is not a previous release"

    def test_nothing_is_released_when_nothing_changed(self, root, github, tmp_path, capsys):
        github.add_dated("2026.12.20", catalogue.build_release(catalogue.load(root), "2026.12.20", sample.REPO).manifest)
        assert run(root, github, tmp_path) == 1
        assert github.writes == []
        assert "nothing to release" in capsys.readouterr().out

    def test_the_commit_has_to_hold_the_previous_release(self, root, github, tmp_path):
        self.previous(root, github)
        assert run(root, github, tmp_path) == 0
        assert github.compared == [("2026.12.20", "abc123")]

    def test_an_older_commit_is_not_released_over_a_newer_release(self, root, github, tmp_path, capsys):
        # "Re-run jobs" on an old run checks out the commit that run had.
        self.previous(root, github)
        github.holds_previous = False
        assert run(root, github, tmp_path) == 1
        assert github.writes == []
        out = capsys.readouterr().out
        assert "2026.12.20" in out and "start a new run" in out

    def test_a_dry_run_of_a_branch_only_says_so(self, root, github, tmp_path, capsys):
        self.previous(root, github)
        github.holds_previous = False
        assert run(root, github, tmp_path, "--dry-run", environ={}) == 0
        assert "a real run would stop" in capsys.readouterr().out

    def test_a_dry_run_of_a_commit_that_github_does_not_know_goes_on(self, root, github, tmp_path, capsys):
        self.previous(root, github)

        def unknown(older, newer):
            raise GitHubError("gh api failed: Not Found (HTTP 404)")

        github.is_ancestor = unknown
        assert run(root, github, tmp_path, "--dry-run", environ={}) == 0
        assert "could not be compared" in capsys.readouterr().out
        assert run(root, github, tmp_path) == 1
        assert github.writes == []

    def test_a_dry_run_without_a_commit_compares_none(self, root, github, tmp_path):
        self.previous(root, github)
        args = ["--catalogue", str(root), "--repo", sample.REPO, "--out", str(tmp_path / "out"), "--dry-run"]
        assert release.run(args, github=github, today=TODAY, environ={}, sleep=lambda seconds: None) == 0
        assert github.compared == []

    @pytest.mark.parametrize("held", ["[]", "{}", "<html>", '{"release": "2026.12.20", "waters": [{}], "sources": []}', '{"release": 1, "waters": [], "sources": []}', '{"release": "2026.12.20", "waters": [], "sources": [], "outlines": "x"}'])
    @pytest.mark.parametrize("extra", [[], ["--mirror-only"]])
    def test_a_published_file_that_is_no_manifest_is_named(self, root, github, tmp_path, capsys, held, extra):
        self.previous(root, github)
        github._put("2026.12.20", "manifest.json", held.encode("utf-8"))
        summary = tmp_path / "summary.md"
        assert run(root, github, tmp_path, *extra, environ={**IN_ACTIONS, "GITHUB_STEP_SUMMARY": str(summary)}) == 1
        assert github.writes == []
        assert "the manifest of release 2026.12.20" in capsys.readouterr().out
        assert "2026.12.20" in summary.read_text("utf-8")


class TestWhatOnlyV0Knows:
    """A lake can still be published the old way, at v0 alone. The mirror
    would drop it."""

    def at_v0(self, github, change, tag="v0"):
        live = dict(sample.manifest(), release=tag)
        change(live["waters"])
        github._put("v0", "manifest.json", json.dumps(live).encode("utf-8"))

    def test_a_lake_the_catalogue_lacks_stops_the_first_release(self, root, github, tmp_path, capsys):
        self.at_v0(github, lambda waters: waters.append(dict(waters[0], id="no-new-lake")))
        assert run(root, github, tmp_path) == 1
        assert github.writes == []
        out = capsys.readouterr().out
        assert "no-new-lake" in out and "split_manifest.py --compare" in out

    def test_a_newer_archive_than_the_catalogue_names_stops_it_too(self, root, github, tmp_path, capsys):
        def newer(waters):
            rotsee = next(w for w in waters if w["id"] == "ch-rotsee")
            rotsee["asset"] = dict(rotsee["asset"], url=f"{sample.BASE}/v0/ch-rotsee-r10.pmtiles")

        self.at_v0(github, newer)
        assert run(root, github, tmp_path) == 1
        assert github.writes == []
        assert "ch-rotsee" in capsys.readouterr().out

    def test_a_dry_run_finds_it_as_well(self, root, github, tmp_path):
        self.at_v0(github, lambda waters: waters.append(dict(waters[0], id="no-new-lake")))
        assert run(root, github, tmp_path, "--dry-run", environ={}) == 1

    def test_without_the_mirror_nothing_is_dropped_so_nothing_stops(self, root, github, tmp_path):
        self.at_v0(github, lambda waters: waters.append(dict(waters[0], id="no-new-lake")))
        assert run(root, github, tmp_path, "--no-mirror") == 0

    def test_an_older_archive_at_v0_is_what_a_release_replaces(self, root, github, tmp_path):
        def older(waters):
            rotsee = next(w for w in waters if w["id"] == "ch-rotsee")
            rotsee["asset"] = dict(rotsee["asset"], url=f"{sample.BASE}/v0/ch-rotsee-r2.pmtiles")

        self.at_v0(github, older)
        assert run(root, github, tmp_path) == 0

    def test_a_lake_the_last_mirror_had_may_be_removed(self, root, github, tmp_path):
        self.at_v0(github, lambda waters: waters.append(dict(waters[0], id="no-new-lake")), tag="2026.12.20")
        TestLaterReleases().previous(root, github)
        assert run(root, github, tmp_path) == 0
        assert b"no-new-lake" not in github.files[("v0", "manifest.json")]

    def test_a_later_release_is_stopped_as_well(self, root, github, tmp_path, capsys):
        # The release before had the mirror off, or the lake came after it.
        self.at_v0(github, lambda waters: waters.append(dict(waters[0], id="no-new-lake")))
        TestLaterReleases().previous(root, github)
        assert run(root, github, tmp_path) == 1
        assert github.writes == []
        out = capsys.readouterr().out
        assert "no-new-lake" in out and "mirror_only" in out

    @pytest.mark.parametrize("extra, environ", [([], IN_ACTIONS), (["--dry-run"], {})])
    def test_mirror_only_names_the_lakes_it_takes_out(self, root, github, tmp_path, capsys, extra, environ):
        self.at_v0(github, lambda waters: waters.append(dict(waters[0], id="no-new-lake")))
        assert run(root, github, tmp_path, "--no-mirror") == 0
        capsys.readouterr()
        assert run(root, github, tmp_path, "--mirror-only", *extra, environ=environ) == 0
        assert "no-new-lake" in capsys.readouterr().out

    def test_mirror_only_says_nothing_of_the_kind_when_no_lake_is_lost(self, root, github, tmp_path, capsys):
        assert run(root, github, tmp_path, "--no-mirror") == 0
        capsys.readouterr()
        assert run(root, github, tmp_path, "--mirror-only") == 0
        assert "takes out" not in capsys.readouterr().out

    @pytest.mark.parametrize("failures", [1, 99])
    def test_a_comparison_that_fails_does_not_stop_the_repair(self, root, github, tmp_path, capsys, failures):
        self.at_v0(github, lambda waters: waters.append(dict(waters[0], id="no-new-lake")))
        assert run(root, github, tmp_path, "--no-mirror") == 0
        capsys.readouterr()
        original, left = github.download, [failures]

        def download(tag, name, folder):
            if tag == "v0" and left[0]:
                left[0] -= 1
                raise GitHubError("HTTP 502: Bad Gateway")
            return original(tag, name, folder)

        github.download = download
        assert run(root, github, tmp_path, "--mirror-only") == 0
        assert json.loads(github.files[("v0", "manifest.json")])["release"] == "2026.12.28"
        out = capsys.readouterr().out
        if failures == 1:
            assert "no-new-lake" in out, "one failed download is tried again"
        else:
            assert "could not be compared" in out and "502" in out

    def test_mirror_only_replaces_a_file_that_is_no_manifest(self, root, github, tmp_path):
        assert run(root, github, tmp_path, "--no-mirror") == 0
        github._put("v0", "manifest.json", b"<html>")
        assert run(root, github, tmp_path, "--mirror-only") == 0
        assert json.loads(github.files[("v0", "manifest.json")])["release"] == "2026.12.28"


class TestRefusals:
    def test_a_catalogue_problem_stops_before_anything_is_written(self, root, github, tmp_path, capsys):
        cat = catalogue.load(root)
        cat.waters["ch-rotsee"]["minZoom"] = 18
        catalogue.write_water(root, cat.waters["ch-rotsee"])
        assert run(root, github, tmp_path) == 1
        assert github.writes == []
        assert "minZoom is above maxZoom" in capsys.readouterr().out

    def test_an_archive_that_is_not_published_stops_it(self, root, github, tmp_path, capsys):
        github.state["v0"]["assets"].pop("ch-rotsee-r3.pmtiles")
        assert run(root, github, tmp_path) == 1
        assert github.writes == []
        assert "is not in store v0" in capsys.readouterr().out

    def test_a_missing_v0_manifest_stops_it_unless_the_mirror_is_off(self, root, github, tmp_path, capsys):
        github.state["v0"]["assets"].pop("manifest.json")
        assert run(root, github, tmp_path) == 1
        assert github.writes == []
        out = capsys.readouterr().out
        assert "--no-mirror" in out and "mirror_only" in out
        assert run(root, github, tmp_path, "--no-mirror") == 0

    @pytest.mark.parametrize("extra, environ", [([], IN_ACTIONS), (["--dry-run"], {})])
    def test_notes_that_github_would_refuse_stop_before_the_draft(self, root, github, tmp_path, capsys, monkeypatch, extra, environ):
        monkeypatch.setattr(release.release_notes, "MAX_CHARACTERS", 100)
        assert run(root, github, tmp_path, *extra, environ=environ) == 1
        assert github.writes == []
        assert "notes" in capsys.readouterr().out

    def test_outside_a_workflow_nothing_is_published(self, root, github, tmp_path, capsys):
        assert run(root, github, tmp_path, environ={}) == 1
        assert github.writes == []
        assert "Release workflow" in capsys.readouterr().out

    def test_a_draft_whose_files_differ_is_not_published(self, root, github, tmp_path, capsys):
        github.spoil_draft = True
        assert run(root, github, tmp_path) == 1
        assert [w[0] for w in github.writes] == ["create_draft"]
        assert github.state["2026.12.28"]["draft"] is True
        assert "draft" in capsys.readouterr().out

    def test_a_draft_without_checksums_is_downloaded_and_compared(self, root, github, tmp_path):
        github.draft_digests = False
        assert run(root, github, tmp_path) == 0
        assert github.state["2026.12.28"]["latest"] is True

    def test_a_draft_without_checksums_and_with_other_bytes_is_not_published(self, root, github, tmp_path):
        github.draft_digests = False
        github.spoil_draft = True
        assert run(root, github, tmp_path) == 1
        assert [w[0] for w in github.writes] == ["create_draft"]

    def test_a_draft_with_a_file_too_many_is_not_published(self, root, github, tmp_path):
        original = github.create_draft

        def with_extra(tag, *args):
            original(tag, *args)
            github._put(tag, "extra.txt", b"x")

        github.create_draft = with_extra
        assert run(root, github, tmp_path) == 1
        assert github.state["2026.12.28"]["draft"] is True

    def test_latest_showing_up_a_moment_later_is_waited_for(self, root, github, tmp_path):
        github.latest_lag = 3  # the list before publishing, then two reads after it
        assert run(root, github, tmp_path) == 0
        assert ("upload_replacing", "v0", "manifest.json") in github.writes

    def test_an_answer_lost_while_publishing_says_how_to_find_out_and_go_on(self, root, github, tmp_path, capsys):
        github.publish_loses_answer = True
        assert run(root, github, tmp_path) == 1
        out = capsys.readouterr().out
        assert "releases page" in out and "mirror_only" in out and "delete the draft" in out

    def test_one_failed_look_after_publishing_does_not_stop_the_mirror(self, root, github, tmp_path):
        github.failing_lists_after_publish = 1
        assert run(root, github, tmp_path) == 0
        assert ("upload_replacing", "v0", "manifest.json") in github.writes

    def test_one_failed_look_at_the_draft_does_not_strand_it(self, root, github, tmp_path):
        original = github.create_draft

        def then_a_read_fails(*args):
            original(*args)
            github.failing_reads = 1

        github.create_draft = then_a_read_fails
        assert run(root, github, tmp_path) == 0
        assert github.state["2026.12.28"]["latest"] is True

    @pytest.mark.parametrize("step", ["create", "look"])
    def test_a_draft_step_that_fails_says_that_nothing_public_changed(self, root, github, tmp_path, capsys, step):
        github.fail_draft = step == "create"
        if step == "look":
            original = github.create_draft

            def then_reads_fail(*args):
                original(*args)
                github.failing_reads = 99

            github.create_draft = then_reads_fail
        assert run(root, github, tmp_path) == 1
        assert [w[0] for w in github.writes] == ["create_draft"]
        out = capsys.readouterr().out
        assert "Nothing public changed" in out and "delete" in out and "502" in out

    def test_a_failed_look_after_publishing_says_the_same(self, root, github, tmp_path, capsys):
        github.failing_lists_after_publish = 99
        assert run(root, github, tmp_path) == 1
        assert "mirror_only" in capsys.readouterr().out

    def test_mirror_only_with_the_mirror_switched_off_is_refused(self, root, github, tmp_path, capsys):
        with pytest.raises(SystemExit) as stopped:
            run(root, github, tmp_path, "--no-mirror", "--mirror-only")
        assert stopped.value.code == 2
        assert github.writes == []
        assert "mirror" in capsys.readouterr().err

    def test_a_release_that_did_not_become_latest_is_reported(self, root, github, tmp_path, capsys):
        github.keep_latest = True
        assert run(root, github, tmp_path) == 1
        out = capsys.readouterr().out
        assert "Latest" in out and "mirror_only" in out
        assert ("upload_replacing", "v0", "manifest.json") not in github.writes


class TestDryRun:
    def test_it_writes_the_files_and_changes_nothing(self, root, github, tmp_path, capsys):
        assert run(root, github, tmp_path, "--dry-run", environ={}) == 0
        assert github.writes == []
        out = tmp_path / "out"
        assert json.loads((out / "manifest.json").read_text("utf-8"))["release"] == "2026.12.28"
        assert (out / "outlines.geojson").exists() and (out / "notes.md").exists()
        assert json.loads((out / "v0" / "manifest.json").read_text("utf-8"))["schemaVersion"] == 0
        text = capsys.readouterr().out
        assert "dry run" in text and "2026.12.28" in text

    def test_even_a_slip_in_the_script_could_not_write(self, github):
        guarded = release.ReadOnly(github)
        assert guarded.release("v0") is not None
        for call in (
            lambda: guarded.create_draft("t", "t", "n", "s", []),
            lambda: guarded.publish("t"),
            lambda: guarded.upload_replacing("v0", "x"),
        ):
            with pytest.raises(release.ReleaseError, match="dry run"):
                call()
        assert github.writes == []

    def test_a_call_it_does_not_know_is_refused(self, github):
        github.delete_draft = lambda tag: github.writes.append(("delete_draft", tag))
        with pytest.raises(release.ReleaseError, match="dry run"):
            release.ReadOnly(github).delete_draft("2026.12.28")
        assert github.writes == []

    def test_problems_are_printed_on_an_output_that_is_not_utf_8(self, root, github, tmp_path, monkeypatch):
        cat = catalogue.load(root)
        cat.sources[0]["licenseUrl"] = "http://\u0142"
        catalogue.write_sources(root, cat.sources)
        raw = io.BytesIO()
        monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(raw, encoding="cp1252"))
        assert run(root, github, tmp_path, "--dry-run", environ={}) == 1
        sys.stdout.flush()
        assert b"nothing was published" in raw.getvalue()

    def test_the_summary_keeps_text_in_angle_brackets(self, root, github, tmp_path):
        cat = catalogue.load(root)
        cat.waters["ch-rotsee"]["asset"]["url"] = f"{sample.BASE}/v0/rotsee.pmtiles"
        catalogue.write_water(root, cat.waters["ch-rotsee"])
        summary = tmp_path / "summary.md"
        run(root, github, tmp_path, "--dry-run", environ={"GITHUB_STEP_SUMMARY": str(summary)})
        assert "ch-rotsee-r&lt;revision&gt;.pmtiles" in summary.read_text("utf-8")


class TestMirror:
    def test_mirror_only_puts_back_a_file_that_a_failed_mirror_deleted(self, root, github, tmp_path):
        github.fail_uploads = 3
        assert run(root, github, tmp_path) == 1
        assert "manifest.json" not in github.state["v0"]["assets"]
        assert run(root, github, tmp_path, "--mirror-only") == 0
        assert json.loads(github.files[("v0", "manifest.json")])["release"] == "2026.12.28"

    def test_mirror_only_needs_the_v0_release(self, root, github, tmp_path, capsys):
        run(root, github, tmp_path, "--no-mirror")
        del github.state["v0"]
        github.writes.clear()
        capsys.readouterr()
        assert run(root, github, tmp_path, "--mirror-only") == 1
        assert github.writes == []
        out = capsys.readouterr().out
        assert "release v0 is missing" in out and "--no-mirror" not in out, "mirror_only refuses that input"

    def test_nothing_is_uploaded_when_v0_cannot_be_looked_at(self, root, github, tmp_path, capsys):
        run(root, github, tmp_path, "--no-mirror")
        github.writes.clear()
        original = github.download

        def then_reads_fail(*args):
            github.failing_reads = 99
            return original(*args)

        github.download = then_reads_fail
        assert run(root, github, tmp_path, "--mirror-only") == 1
        assert github.writes == []
        out = capsys.readouterr().out
        assert "could not be looked at" in out and "mirror_only" in out

    def test_an_upload_is_not_repeated_while_its_result_is_unknown(self, root, github, tmp_path, capsys):
        # The upload arrives, its answer is lost, and then GitHub is away: a
        # second upload would delete the right file first.
        original = github.upload_replacing

        def then_an_outage(tag, path):
            try:
                original(tag, path)
            finally:
                github.failing_reads = 99

        github.upload_loses_answer = 1
        github.upload_replacing = then_an_outage
        assert run(root, github, tmp_path) == 1
        assert [w[0] for w in github.writes].count("upload_replacing") == 1
        assert json.loads(github.files[("v0", "manifest.json")])["release"] == "2026.12.28"
        assert "mirror_only" in capsys.readouterr().out

    def test_a_late_view_after_a_lost_answer_does_not_upload_again(self, root, github, tmp_path):
        github.upload_loses_answer = 1
        github.stale_looks = 2
        assert run(root, github, tmp_path) == 0
        assert [w[0] for w in github.writes].count("upload_replacing") == 1

    def test_an_upload_whose_answer_was_lost_is_not_repeated(self, root, github, tmp_path):
        github.upload_loses_answer = 1
        assert run(root, github, tmp_path) == 0
        assert [w[0] for w in github.writes].count("upload_replacing") == 1

    def test_the_last_upload_counts_too_when_its_answer_was_lost(self, root, github, tmp_path):
        github.fail_uploads = 2
        github.upload_loses_answer = 1
        assert run(root, github, tmp_path) == 0
        assert [w[0] for w in github.writes].count("upload_replacing") == 3

    def test_a_look_that_is_a_step_behind_does_not_upload_again(self, root, github, tmp_path):
        github.stale_looks = 2
        assert run(root, github, tmp_path) == 0
        assert [w[0] for w in github.writes].count("upload_replacing") == 1

    def test_a_file_that_is_already_right_is_left_alone(self, root, github, tmp_path, capsys):
        run(root, github, tmp_path)
        github.writes.clear()
        capsys.readouterr()
        assert run(root, github, tmp_path, "--mirror-only") == 0
        assert github.writes == []
        assert "already" in capsys.readouterr().out

    def test_a_failed_upload_is_tried_again(self, root, github, tmp_path):
        github.fail_uploads = 2
        assert run(root, github, tmp_path) == 0
        assert [w[0] for w in github.writes].count("upload_replacing") == 3
        assert json.loads(github.files[("v0", "manifest.json")])["release"] == "2026.12.28"

    def test_without_a_checksum_from_github_the_file_is_downloaded_and_compared(self, root, github, tmp_path):
        github.mirror_digests = False
        assert run(root, github, tmp_path) == 0
        assert [w[0] for w in github.writes].count("upload_replacing") == 1, "a good upload is not repeated"

    def test_a_failed_look_at_the_result_does_not_upload_again(self, root, github, tmp_path):
        original = github.upload_replacing

        def then_reads_fail(tag, path):
            original(tag, path)
            github.failing_reads = 2

        github.upload_replacing = then_reads_fail
        assert run(root, github, tmp_path) == 0
        assert [w[0] for w in github.writes].count("upload_replacing") == 1

    def test_a_result_that_cannot_be_read_at_all_is_reported_as_unchecked(self, root, github, tmp_path, capsys):
        original = github.upload_replacing

        def then_reads_fail(tag, path):
            original(tag, path)
            github.failing_reads = 99

        github.upload_replacing = then_reads_fail
        assert run(root, github, tmp_path) == 1
        assert [w[0] for w in github.writes].count("upload_replacing") == 1
        assert "could not be checked" in capsys.readouterr().out

    def test_when_it_keeps_failing_the_message_says_what_to_do(self, root, github, tmp_path, capsys):
        github.fail_uploads = 99
        assert run(root, github, tmp_path) == 1
        out = capsys.readouterr().out
        assert "2026.12.28 is published" in out and "mirror_only" in out
        assert github.state["2026.12.28"]["latest"] is True

    def test_mirror_only_repeats_it_from_the_release_that_is_latest(self, root, github, tmp_path):
        run(root, github, tmp_path, "--no-mirror")
        github.writes.clear()
        assert run(root, github, tmp_path, "--mirror-only") == 0
        assert github.writes == [("upload_replacing", "v0", "manifest.json")]
        mirror = json.loads(github.files[("v0", "manifest.json")])
        assert (mirror["schemaVersion"], mirror["release"]) == (0, "2026.12.28")

    def test_mirror_only_follows_a_rollback(self, root, github, tmp_path):
        older = catalogue.build_release(catalogue.load(root), "2026.12.20", sample.REPO).manifest
        github.add_dated("2026.12.20", older, latest=True)
        newer = catalogue.build_release(catalogue.load(root), "2026.12.27", sample.REPO).manifest
        github.add_dated("2026.12.27", newer, latest=False)
        assert run(root, github, tmp_path, "--mirror-only") == 0
        assert json.loads(github.files[("v0", "manifest.json")])["release"] == "2026.12.20"

    def test_mirror_only_needs_a_dated_release_that_is_latest(self, root, github, tmp_path, capsys):
        assert run(root, github, tmp_path, "--mirror-only") == 1
        assert github.writes == []
        assert "no dated release is marked Latest" in capsys.readouterr().out

    def test_mirror_only_as_a_dry_run_uploads_nothing(self, root, github, tmp_path):
        run(root, github, tmp_path, "--no-mirror")
        github.writes.clear()
        assert run(root, github, tmp_path, "--mirror-only", "--dry-run", environ={}) == 0
        assert github.writes == []
        assert (tmp_path / "out" / "v0" / "manifest.json").exists()
