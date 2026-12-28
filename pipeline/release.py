"""Publish the catalogue as a dated release. Run by the Release workflow.

In this order, and stopping at the first thing that is wrong:

1. Check the catalogue, with the network: every archive it names must be
   published with the stated size and SHA-256 (check_catalogue.py).
2. Pick the tag: today's date (UTC) as YYYY.MM.DD, then .2, .3 on one day.
3. Assemble manifest.json (schema version 1) and outlines.geojson, and write
   the notes by comparing with the previous dated release. Stop if no
   lake, outline or source changed.
4. Create the release as a draft that holds the two files, and compare what
   GitHub received with what was assembled.
5. Publish it as a full release marked Latest. From then on
   releases/latest/download/manifest.json is this manifest.
6. Unless --no-mirror: replace v0/manifest.json with the same manifest in
   schema version 0 form, for app builds that still read that address.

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
import json
import os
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
MIRROR_ATTEMPTS = 3
LATEST_CHECKS = 3
WRITES = ("create_draft", "publish", "upload_replacing")


class ReleaseError(Exception):
    """The release cannot go on; the message says why and what to do."""


class ReadOnly:
    """A GitHub that can be read but not changed, for a dry run: even a slip
    in this script could not publish through it."""

    def __init__(self, github):
        self._github = github

    def __getattr__(self, name: str):
        if name in WRITES:
            def refuse(*args, **kwargs):
                raise ReleaseError(f"{name} was called in a dry run; nothing was changed")

            return refuse
        return getattr(self._github, name)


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


def _check_mirror_target(github) -> None:
    target = github.release(MIRROR_TAG)
    if target is None or catalogue.MANIFEST_NAME not in target["assets"]:
        raise ReleaseError(
            f"release {MIRROR_TAG} or its {catalogue.MANIFEST_NAME} is missing, so there is nothing to mirror to; "
            "run again with the mirror switched off (--no-mirror)"
        )


def previous_manifest(github, releases: list[dict], folder: Path) -> dict | None:
    """The manifest of the newest published dated release, or None."""
    published = [r["tag_name"] for r in releases if not r["draft"] and not r["prerelease"]]
    tag = newest_dated(published)
    if tag is None:
        return None
    path = github.download(tag, catalogue.MANIFEST_NAME, folder / "previous" / tag)
    try:
        return json.loads(path.read_text("utf-8"))
    except ValueError as ex:
        raise ReleaseError(f"the manifest of release {tag} cannot be read: {ex}") from ex


def _draft_holds(github, tag: str, files: list[Path], out: Path) -> bool:
    """Whether the draft holds exactly these files, compared by size and
    SHA-256. Where GitHub reports no checksum for a file, the file is
    downloaded from the draft and hashed here."""
    draft = github.release(tag)
    if draft is None or not draft["draft"] or set(draft["assets"]) != {p.name for p in files}:
        return False
    return all(_asset_is(github, draft, tag, path, out / "draft") for path in files)


def _asset_is(github, release: dict, tag: str, path: Path, folder: Path) -> bool:
    """Whether the release holds this file under its name: same size and
    SHA-256. Without a checksum from GitHub, the asset is downloaded."""
    held = release["assets"].get(path.name)
    if held is None or held.get("size") != path.stat().st_size:
        return False
    digest = held.get("digest") or f"sha256:{_sha256(github.download(tag, path.name, folder))}"
    return digest == f"sha256:{_sha256(path)}"


def mirror(github, path: Path, out: Path, sleep: Callable[[float], None]) -> None:
    """Replaces v0/manifest.json with the file at path and checks the result.

    Replacing an asset deletes it and uploads the new one, so every upload
    empties the address for a moment, and a failed one leaves it empty. So
    a failed upload is tried again, but a good one is never repeated: when
    only the look at the result fails, the look is tried again, not the
    upload."""
    error = "not tried"
    for attempt in range(1, MIRROR_ATTEMPTS + 1):
        try:
            github.upload_replacing(MIRROR_TAG, path)
        except GitHubError as ex:
            error = str(ex)
        else:
            if _mirror_holds(github, path, out, sleep):
                return
            error = "GitHub holds another file than the one uploaded"
        if attempt < MIRROR_ATTEMPTS:
            sleep(5 * attempt)
    raise ReleaseError(f"{MIRROR_TAG}/{catalogue.MANIFEST_NAME} could not be replaced: {error}")


def _mirror_holds(github, path: Path, out: Path, sleep: Callable[[float], None]) -> bool:
    """Whether v0 now holds the file. Reading is tried several times; if it
    cannot be read at all, that is an error of its own, not a reason to
    upload again."""
    error = "not tried"
    for attempt in range(1, MIRROR_ATTEMPTS + 1):
        try:
            held = github.release(MIRROR_TAG)
            return held is not None and _asset_is(github, held, MIRROR_TAG, path, out / "check")
        except GitHubError as ex:
            error = str(ex)
            if attempt < MIRROR_ATTEMPTS:
                sleep(5 * attempt)
    raise ReleaseError(
        f"{MIRROR_TAG}/{catalogue.MANIFEST_NAME} was uploaded but could not be checked: {error}. "
        "Open the address in a browser; if it is not the new manifest, run the Release workflow with mirror_only ticked"
    )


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
    previous = previous_manifest(github, releases, out)
    built = catalogue.build_release(cat, tag, repository)
    if not release_notes.changed(previous, built.manifest):
        raise ReleaseError(f"no lake, outline or source changed since release {previous['release']}; nothing to release")

    manifest = _write(out / catalogue.MANIFEST_NAME, built.manifest_bytes)
    outlines = _write(out / catalogue.OUTLINES_NAME, built.outlines_bytes)
    mirror_file = _write(out / MIRROR_DIR / catalogue.MANIFEST_NAME, catalogue.manifest_bytes(catalogue.schema0(built.manifest)))
    notes = _write(out / NOTES_NAME, release_notes.write(previous, built.manifest).encode("utf-8"))
    say(f"assembled release {tag} in {out}" + (f" (previous: {previous['release']})" if previous else " (the first dated release)"))

    if dry_run:
        say(f"dry run: would create {tag} as a draft with {manifest.name} and {outlines.name}, publish it as Latest"
            + (f", and replace {MIRROR_TAG}/{catalogue.MANIFEST_NAME}" if do_mirror else "; the mirror is switched off"))
        return tag

    github.create_draft(tag, f"Lake pack {tag}", notes, target, [manifest, outlines])
    if not _draft_holds(github, tag, [manifest, outlines], out):
        raise ReleaseError(
            f"the draft {tag} does not hold exactly the two assembled files, so it was not published. "
            "Nothing public changed. Delete the draft on the releases page and run the workflow again."
        )
    try:
        github.publish(tag)
        state = None
        for attempt in range(LATEST_CHECKS):  # GitHub may take a moment to show it
            state = {r["tag_name"]: r for r in github.releases()}.get(tag)
            if state is not None and state["latest"]:
                break
            if attempt < LATEST_CHECKS - 1:
                sleep(3)
    except GitHubError as ex:
        raise ReleaseError(
            f"publishing {tag} did not finish cleanly ({ex}), so it may or may not be public. Look at the releases page: "
            f"if {tag} is there as the latest release, run the Release workflow again with mirror_only ticked; "
            "if it is still a draft, delete the draft and run the workflow again."
        ) from ex
    if state is None or state["draft"] or state["prerelease"] or not state["latest"]:
        raise ReleaseError(
            f"release {tag} was published but is not shown as a full release marked Latest: {state}. "
            "Check it on the releases page and set it as the latest release by hand."
        )
    say(f"release {tag} is published and marked Latest")

    if do_mirror:
        try:
            mirror(github, mirror_file, out, sleep)
        except ReleaseError as ex:
            raise ReleaseError(
                f"release {tag} is published and Latest, but the mirror failed: {ex}. "
                "Run the Release workflow again with mirror_only ticked."
            ) from ex
        say(f"{MIRROR_TAG}/{catalogue.MANIFEST_NAME} replaced with the schema version 0 form of release {tag}")
    else:
        say(f"the mirror is switched off: {MIRROR_TAG}/{catalogue.MANIFEST_NAME} was left as it is")
    return tag


def mirror_only(github, out: Path, dry_run: bool, sleep: Callable[[float], None], say: Callable[[str], None]) -> str:
    """Step 6 alone, for the dated release that is marked Latest (after a
    failed mirror, or after a rollback). Returns that release's tag."""
    latest = [r["tag_name"] for r in github.releases() if r["latest"] and catalogue.is_dated(r["tag_name"])]
    if not latest:
        raise ReleaseError("no dated release is marked Latest, so there is nothing to mirror")
    tag = latest[0]
    _check_mirror_target(github)
    manifest = json.loads(github.download(tag, catalogue.MANIFEST_NAME, out / "latest").read_text("utf-8"))
    try:
        mirror_bytes = catalogue.manifest_bytes(catalogue.schema0(manifest))
    except catalogue.CatalogueError as ex:
        raise ReleaseError(f"the manifest of release {tag}: {ex}") from ex
    mirror_file = _write(out / MIRROR_DIR / catalogue.MANIFEST_NAME, mirror_bytes)
    if dry_run:
        say(f"dry run: would replace {MIRROR_TAG}/{catalogue.MANIFEST_NAME} with the schema version 0 form of release {tag}")
        return tag
    mirror(github, mirror_file, out, sleep)
    say(f"{MIRROR_TAG}/{catalogue.MANIFEST_NAME} replaced with the schema version 0 form of release {tag}")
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
        print(line, flush=True)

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
            f.write("\n".join(f"- {line}" for line in shown) + "\n")
    return code


if __name__ == "__main__":
    sys.exit(run())
