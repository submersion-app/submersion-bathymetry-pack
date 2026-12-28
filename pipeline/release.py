"""Publish the catalogue as a dated release. Run by the Release workflow.

In this order, and stopping at the first thing that is wrong:

1. Check the catalogue, with the network: every archive it names must be
   published with the stated size and SHA-256 (check_catalogue.py).
2. Pick the tag: today's date (UTC) as YYYY.MM.DD, then .2, .3 on one day.
   Stop if the commit is older than the previous dated release's.
3. Assemble manifest.json (schema version 1) and outlines.geojson, and write
   the notes by comparing with the previous dated release. Stop if no
   lake, outline or source changed, or if the mirror would drop a lake
   that was published the old way, at v0 alone.
4. Create the release as a draft that holds the two files, and compare what
   GitHub received with what was assembled.
5. Publish it as a full release marked Latest. From then on
   releases/latest/download/manifest.json is this manifest.
6. Unless --no-mirror: replace v0/manifest.json with the same manifest in
   schema version 0 form, for app builds that still read that address.
   A file that is already right is left alone.

Nothing is changed on GitHub before step 4. --dry-run stops after step 3
and leaves the files in --out to look at. Outside a GitHub workflow only a
dry run is possible.

    python pipeline/release.py --dry-run
    python pipeline/release.py --mirror-only    # repeat step 6 for the release that is Latest
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import html
import json
import os
import re
import sys
import time
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path

import catalogue
import check_catalogue
import release_notes
from github_releases import GitHub, GitHubError

MIRROR_TAG = "v0"
MIRROR_DIR = "v0"
NOTES_NAME = "notes.md"
UPLOAD_ATTEMPTS = 3
LOOKS = 4  # at the result of a write, with a longer pause after each
READS = ("repository", "release", "releases", "tag_names", "is_ancestor", "download")


class ReleaseError(Exception):
    """The release cannot go on; the message says why and what to do."""


class ReadOnly:
    """A GitHub that can be read but not changed, for a dry run: even a slip
    in this script could not publish through it. It passes on the calls
    known to read and refuses every other, so a new one is refused too."""

    def __init__(self, github):
        self._github = github

    def __getattr__(self, name: str):
        if name in READS:
            return getattr(self._github, name)

        def refuse(*args, **kwargs):
            raise ReleaseError(f"{name} was called in a dry run; nothing was changed")

        return refuse


# Tags


def _number(tag: str) -> tuple[str, int]:
    """A dated tag as (date part, number within the day)."""
    number = tag[11:]  # what follows YYYY.MM.DD and its dot
    return tag[:10], int(number) if number else 1


def newest_dated(tags: Iterable[str]) -> str | None:
    dated = [t for t in tags if catalogue.is_dated(t)]
    return max(dated, key=_number) if dated else None


def next_tag(today: datetime.date, tags: Iterable[str]) -> str:
    """Today's tag: the date, or the date with the next number of the day."""
    date = today.strftime("%Y.%m.%d")
    taken = [_number(t)[1] for t in tags if catalogue.is_dated(t) and t[:10] == date]
    return date if not taken else f"{date}.{max(taken) + 1}"


# Steps


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _write(path: Path, data: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _seen(look: Callable[[], bool], sleep: Callable[[float], None], wait_for_it: bool = True) -> bool:
    """Whether a look at GitHub finds what was written there.

    A look can fail, and what it shows can be a moment behind the write, so
    it is repeated. False when GitHub answers and does not show it;
    GitHubError when the last look got no answer: then nobody knows. With
    wait_for_it=False the first answer counts, and only failed looks are
    repeated."""
    for attempt in range(1, LOOKS + 1):
        failure = None
        try:
            if look():
                return True
            if not wait_for_it:
                return False
        except GitHubError as ex:
            failure = ex
        if attempt < LOOKS:
            sleep(3 * attempt)
    if failure is not None:
        raise failure
    return False


def _is_manifest(data) -> bool:
    """Whether this has what the notes and the mirror read. The full check
    is the schema's, before a manifest is published."""

    def entries(key: str, *texts: str) -> bool:
        items = data.get(key)
        return isinstance(items, list) and all(isinstance(i, dict) and all(isinstance(i.get(t), str) for t in texts) for i in items)

    return (
        isinstance(data, dict)
        and isinstance(data.get("release"), str)
        and isinstance(data.get("outlines") or {}, dict)
        and entries("sources", "id", "name")
        and entries("waters", "id", "name", "country")
        and all(isinstance(w.get("asset"), dict) and isinstance(w["asset"].get("sha256"), str) for w in data["waters"])
    )


def published_manifest(github, tag: str, out: Path) -> dict:
    """The manifest a release holds."""
    path = github.download(tag, catalogue.MANIFEST_NAME, out / "published" / tag)
    try:
        manifest = json.loads(path.read_text("utf-8"))
    except (OSError, ValueError) as ex:
        raise ReleaseError(f"the manifest of release {tag} cannot be read: {ex}") from ex
    if not _is_manifest(manifest):
        raise ReleaseError(f"the manifest of release {tag} is not a manifest of the pack; look at its files on the releases page")
    return manifest


def _check_mirror_target(github, only_mirror: bool = False) -> dict:
    """The release v0, which a mirror needs. Its manifest.json is there too,
    unless a mirror failed: putting it back is what --mirror-only is for."""
    target = github.release(MIRROR_TAG)
    if target is None:
        advice = "find out why on the releases page" if only_mirror else "switch the mirror off (--no-mirror)"
        raise ReleaseError(f"release {MIRROR_TAG} is missing, so there is nothing to mirror to; {advice}")
    if not only_mirror and catalogue.MANIFEST_NAME not in target["assets"]:
        raise ReleaseError(
            f"release {MIRROR_TAG} has no {catalogue.MANIFEST_NAME}. If an earlier mirror failed, run the Release workflow with "
            "mirror_only ticked: that puts the file back. Then run the release again. Otherwise find out why the file is gone, "
            "or run with the mirror switched off (--no-mirror)"
        )
    return target


def _check_commit(github, before: str, target: str, dry_run: bool, say: Callable[[str], None]) -> None:
    """Stops a release of a commit that does not hold the previous one:
    running an old workflow run again checks out the commit it had."""
    try:
        if github.is_ancestor(before, target):
            return
    except GitHubError as ex:
        if not dry_run:
            raise
        say(f"commit {target[:12]} could not be compared with release {before} ({ex}); a real run needs that")
        return
    text = f"commit {target[:12]} does not hold what release {before} was cut from, so releasing it would take changes back"
    if dry_run:
        say(f"{text}; a real run would stop here")
        return
    raise ReleaseError(
        f"{text}. Nothing was published. Do not run an old workflow run again: start a new run of the Release workflow from main"
    )


def _revision(water: dict) -> int:
    """The revision in an archive's name (<id>-r<n>.pmtiles), or 0."""
    found = re.search(r"-r([0-9]+)\.pmtiles\Z", str(water["asset"].get("url")))
    return int(found[1]) if found else 0


def _only_at_v0(github, manifest: dict, out: Path) -> str:
    """The ids of the lakes that v0/manifest.json lists, or lists a newer
    archive of, and this manifest does not. They were published the old way,
    and a mirror drops them. Empty when there are none, and when v0 holds a
    mirror (its release is a dated tag): then a lake missing here was
    removed."""
    held = published_manifest(github, MIRROR_TAG, out)
    if catalogue.is_dated(held["release"]):
        return ""
    mine = {w["id"]: w for w in manifest["waters"]}
    lost = sorted(w["id"] for w in held["waters"] if w["id"] not in mine or _revision(w) > _revision(mine[w["id"]]))
    return ", ".join(lost[:20]) + (f" and {len(lost) - 20} more" if len(lost) > 20 else "")


def _asset_is(github, release: dict, tag: str, path: Path, folder: Path) -> bool:
    """Whether the release holds this file under its name: same size and
    SHA-256. Without a checksum from GitHub, the asset is downloaded."""
    held = release["assets"].get(path.name)
    if held is None or held.get("size") != path.stat().st_size:
        return False
    digest = held.get("digest") or f"sha256:{_sha256(github.download(tag, path.name, folder))}"
    return digest == f"sha256:{_sha256(path)}"


def _draft_is(github, tag: str, files: list[Path], out: Path) -> bool:
    """Whether the draft holds exactly these files."""
    draft = github.release(tag)
    if draft is None or not draft["draft"] or set(draft["assets"]) != {p.name for p in files}:
        return False
    return all(_asset_is(github, draft, tag, path, out / "draft") for path in files)


def mirror(github, path: Path, out: Path, sleep: Callable[[float], None]) -> bool:
    """Makes v0/manifest.json the file at path. False if it already was.

    Replacing an asset deletes it and uploads the new one, so every upload
    empties the address for a moment, and a failed one leaves it empty. So
    v0 is looked at before every upload, and nothing is uploaded over a file
    that is right (an upload can arrive and only GitHub's answer be lost) or
    that cannot be looked at."""

    def holds() -> bool:
        held = github.release(MIRROR_TAG)
        return held is not None and _asset_is(github, held, MIRROR_TAG, path, out / "check")

    name = f"{MIRROR_TAG}/{catalogue.MANIFEST_NAME}"
    again = "run the Release workflow with mirror_only ticked"
    state, error = "could not be looked at, so nothing was uploaded", ""
    for uploads in range(UPLOAD_ATTEMPTS + 1):
        try:
            # After an upload its result may show late, so wait for it.
            if _seen(holds, sleep, wait_for_it=uploads > 0):
                return uploads > 0
        except GitHubError as ex:
            raise ReleaseError(f"{name} {state}: {ex}. Open the address in a browser; if it is not the new manifest, {again}") from ex
        if uploads == UPLOAD_ATTEMPTS:
            break
        try:
            github.upload_replacing(MIRROR_TAG, path)
            state, error = "was uploaded but could not be checked", "GitHub holds another file than the one uploaded"
        except GitHubError as ex:
            state, error = f"may be missing: an upload failed ({ex}), and the result could not be checked", str(ex)
    raise ReleaseError(f"{name} could not be replaced: {error}. It may be missing or old now: {again}")


def _mirror_done(uploaded: bool, tag: str) -> str:
    done = "replaced with" if uploaded else "already is"
    return f"{MIRROR_TAG}/{catalogue.MANIFEST_NAME} {done} the schema version 0 form of release {tag}"


def release(cat_root: Path, github, repository: str, out: Path, today: datetime.date, target: str | None,
            do_mirror: bool, dry_run: bool, sleep: Callable[[float], None], say: Callable[[str], None]) -> str:
    """Steps 1 to 6. Returns the tag."""
    cat = catalogue.load(cat_root)
    problems = check_catalogue.check(cat, repository)
    problems += check_catalogue.check_published(cat, github, repository)
    if problems:
        raise ReleaseError("\n".join([*problems, f"{len(problems)} problem(s) in the catalogue; nothing was published"]))
    say(f"catalogue checked: {len(cat.waters)} lakes, {len(cat.sources)} sources, every archive published as stated")
    if do_mirror:
        _check_mirror_target(github)

    releases = github.releases()
    # Git tags count too: one left behind by a deleted release would be
    # reused, and would keep pointing at its old commit.
    taken = [r["tag_name"] for r in releases] + github.tag_names(today.strftime("%Y.%m.%d"))
    tag = next_tag(today, taken)
    before = newest_dated(r["tag_name"] for r in releases if not r["draft"] and not r["prerelease"])
    if before and target:
        _check_commit(github, before, target, dry_run, say)
    previous = published_manifest(github, before, out) if before else None
    built = catalogue.build_release(cat, tag, repository)
    if not release_notes.changed(previous, built.manifest):
        raise ReleaseError(f"no lake, outline or source changed since release {before}; nothing to release")
    if do_mirror and (lost := _only_at_v0(github, built.manifest, out)):
        raise ReleaseError(
            f"{MIRROR_TAG}/{catalogue.MANIFEST_NAME} lists lakes, or newer archives of them, that the catalogue does not have, "
            f"and the mirror would drop them: {lost}. Nothing was published. Add them to the catalogue "
            "(python pipeline/split_manifest.py --compare lists every difference). To drop them on purpose, run with the "
            "mirror switched off (--no-mirror), then with mirror_only ticked"
        )

    manifest = _write(out / catalogue.MANIFEST_NAME, built.manifest_bytes)
    outlines = _write(out / catalogue.OUTLINES_NAME, built.outlines_bytes)
    mirror_file = _write(out / MIRROR_DIR / catalogue.MANIFEST_NAME, catalogue.manifest_bytes(catalogue.schema0(built.manifest)))
    text = release_notes.write(previous, built.manifest)
    notes = _write(out / NOTES_NAME, text.encode("utf-8"))
    if len(text) > release_notes.MAX_CHARACTERS:
        raise ReleaseError(
            f"the notes have {len(text):,} characters even at their shortest, more than the {release_notes.MAX_CHARACTERS:,} "
            f"that fit on a releases page. Nothing was published. See {notes} for what fills them, and shorten it in release_notes.py"
        )
    say(f"assembled release {tag} in {out}" + (f" (previous: {before})" if before else " (the first dated release)"))

    if dry_run:
        say(f"dry run: would create {tag} as a draft with {manifest.name} and {outlines.name}, publish it as Latest"
            + (f", and replace {MIRROR_TAG}/{catalogue.MANIFEST_NAME}" if do_mirror else "; the mirror is switched off"))
        return tag

    try:
        github.create_draft(tag, f"Lake pack {tag}", notes, target, [manifest, outlines])
        drafted = _seen(lambda: _draft_is(github, tag, [manifest, outlines], out), sleep)
    except GitHubError as ex:
        raise ReleaseError(
            f"the draft {tag} could not be made or checked ({ex}), so it was not published. Nothing public changed. "
            "If the releases page shows the draft, delete it. Then run the workflow again."
        ) from ex
    if not drafted:
        raise ReleaseError(
            f"the draft {tag} does not hold exactly the two assembled files, so it was not published. "
            "Nothing public changed. Delete the draft on the releases page and run the workflow again."
        )

    def is_latest() -> bool:
        found = {r["tag_name"]: r for r in github.releases()}.get(tag)
        return found is not None and found["latest"] and not found["draft"] and not found["prerelease"]

    try:
        github.publish(tag)
        shown = _seen(is_latest, sleep)
    except GitHubError as ex:
        raise ReleaseError(
            f"publishing {tag} did not finish cleanly ({ex}), so it may or may not be public. Look at the releases page: "
            f"if {tag} is there as the latest release, run the Release workflow again with mirror_only ticked; "
            "if it is still a draft, delete the draft and run the workflow again."
        ) from ex
    if not shown:
        raise ReleaseError(
            f"release {tag} was published but is not shown as a full release marked Latest. "
            "Check it on the releases page and set it as the latest release by hand"
            + (", then run the Release workflow with mirror_only ticked." if do_mirror else ".")
        )
    say(f"release {tag} is published and marked Latest")

    if do_mirror:
        try:
            uploaded = mirror(github, mirror_file, out, sleep)
        except ReleaseError as ex:
            raise ReleaseError(f"release {tag} is published and Latest, but the mirror failed: {ex}") from ex
        say(_mirror_done(uploaded, tag))
    else:
        say(f"the mirror is switched off: {MIRROR_TAG}/{catalogue.MANIFEST_NAME} was left as it is")
    return tag


def mirror_only(github, out: Path, dry_run: bool, sleep: Callable[[float], None], say: Callable[[str], None]) -> str:
    """Step 6 alone, for the dated release that is marked Latest (after a
    failed mirror, or after a rollback). It names the lakes that go from v0
    with it and does not stop for them. Returns that release's tag."""
    latest = [r["tag_name"] for r in github.releases() if r["latest"] and catalogue.is_dated(r["tag_name"])]
    if not latest:
        raise ReleaseError("no dated release is marked Latest, so there is nothing to mirror")
    tag = latest[0]
    target = _check_mirror_target(github, only_mirror=True)
    manifest = published_manifest(github, tag, out)
    try:
        mirror_bytes = catalogue.manifest_bytes(catalogue.schema0(manifest))
    except catalogue.CatalogueError as ex:
        raise ReleaseError(f"the manifest of release {tag}: {ex}") from ex
    mirror_file = _write(out / MIRROR_DIR / catalogue.MANIFEST_NAME, mirror_bytes)
    lost = ""

    def compare() -> bool:
        nonlocal lost
        lost = _only_at_v0(github, manifest, out)
        return True

    if catalogue.MANIFEST_NAME in target["assets"]:
        try:
            _seen(compare, sleep)
        except ReleaseError:
            pass  # v0 holds no manifest, and replacing it is the repair
        except GitHubError as ex:
            # Only the names are lost with this: mirror() looks at v0 itself.
            say(f"{MIRROR_TAG}/{catalogue.MANIFEST_NAME} could not be compared ({ex}), so lakes that only it lists are not named here")
    if lost:
        say(f"the mirror takes out lakes, or newer archives of them, that only {MIRROR_TAG}/{catalogue.MANIFEST_NAME} lists: {lost}")
    if dry_run:
        say(f"dry run: would replace {MIRROR_TAG}/{catalogue.MANIFEST_NAME} with the schema version 0 form of release {tag}")
        return tag
    say(_mirror_done(mirror(github, mirror_file, out, sleep), tag))
    return tag


def run(argv: list[str] | None = None, github=None, today: datetime.date | None = None,
        environ: Mapping[str, str] = os.environ, sleep: Callable[[float], None] = time.sleep) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repo", default=catalogue.REPOSITORY, help="owner/name of the repository to release in")
    parser.add_argument("--catalogue", type=Path, default=catalogue.ROOT)
    parser.add_argument("--out", type=Path, default=Path("build") / "release", help="folder for the assembled files")
    parser.add_argument("--target", help="the commit the release's tag points at (default: the default branch)")
    parser.add_argument("--no-mirror", action="store_true", help=f"leave {MIRROR_TAG}/manifest.json as it is")
    parser.add_argument("--mirror-only", action="store_true", help="publish no release; repeat the mirror for the release that is Latest")
    parser.add_argument("--dry-run", action="store_true", help="check, assemble and write the notes; change nothing on GitHub")
    args = parser.parse_args(argv)
    if args.mirror_only and args.no_mirror:
        parser.error("--mirror-only with the mirror switched off (--no-mirror, or mirror_v0 unticked) asks for nothing")

    lines: list[str] = []

    def say(line: str) -> None:
        lines.append(line)
        catalogue.say(line)

    if not args.dry_run and environ.get("GITHUB_ACTIONS") != "true":
        print("Releases are published by the Release workflow, not from a machine. Use --dry-run to see what it would do.")
        return 1
    github = github or GitHub(args.repo)
    if args.dry_run:
        github = ReadOnly(github)
    today = today or datetime.datetime.now(datetime.timezone.utc).date()
    code = 0
    try:
        if args.mirror_only:
            mirror_only(github, args.out, args.dry_run, sleep, say)
        else:
            release(args.catalogue, github, args.repo, args.out, today, args.target,
                    not args.no_mirror, args.dry_run, sleep, say)
    except (ReleaseError, catalogue.CatalogueError, GitHubError) as ex:
        say(str(ex))
        code = 1
    summary = environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        shown = [part for line in lines for part in line.splitlines()][-60:]
        with Path(summary).open("a", encoding="utf-8") as f:
            # Escaped: the summary is Markdown, where <revision> would be a tag and vanish.
            f.write("\n".join(f"- {html.escape(line, quote=False)}" for line in shown) + "\n")
    return code


if __name__ == "__main__":
    sys.exit(run())
