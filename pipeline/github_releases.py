"""The releases of the pack repository, through the GitHub CLI (gh).

Everything that talks to GitHub goes through the GitHub class, so the
checker and the release script can be tested with a stand-in and never
reach the network in a test. gh reads its login from the machine (gh auth
login) or, in a workflow, from GH_TOKEN.
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable, Iterable
from pathlib import Path

Runner = Callable[[list[str]], tuple[int, str, str]]

# For one call. The largest file sent or fetched has about 14 MB. Without a
# limit the workflow's own would end a call that hangs, and with it the
# script, before it can say what to do.
SECONDS = 120


class GitHubError(Exception):
    """gh failed, or answered something that cannot be used."""


def run_gh(args: list[str]) -> tuple[int, str, str]:
    """Runs gh with these arguments: (exit code, standard output, standard error)."""
    try:
        done = subprocess.run(["gh", *args], capture_output=True, text=True, encoding="utf-8", timeout=SECONDS)
    except FileNotFoundError as ex:
        raise GitHubError("the GitHub CLI (gh) is not installed; see https://cli.github.com") from ex
    except subprocess.TimeoutExpired as ex:
        raise GitHubError(f"gh {' '.join(args[:3])} did not finish within {SECONDS} seconds") from ex
    return done.returncode, done.stdout, done.stderr


class GitHub:
    def __init__(self, repository: str, run: Runner | None = None):
        self.repository = repository
        self._run = run or run_gh

    def _gh(self, *args: str) -> str:
        code, out, err = self._run(list(args))
        if code != 0:
            raise GitHubError(f"gh {' '.join(args[:3])} failed: {err.strip() or out.strip()}")
        return out

    def _json(self, *args: str):
        out = self._gh(*args)
        try:
            return json.loads(out)
        except ValueError as ex:
            raise GitHubError(f"gh {' '.join(args[:3])} did not answer with JSON: {out[:200]!r}") from ex

    def release(self, tag: str) -> dict | None:
        """A release and its assets by tag, drafts included; None if there is none.

        {"tag_name", "draft", "prerelease", "assets": {name: {"size", "digest"}}},
        where digest is "sha256:<hex>" as GitHub computed it on upload."""
        try:
            data = self._json(
                "release", "view", tag, "--repo", self.repository, "--json", "tagName,isDraft,isPrerelease,assets"
            )
        except GitHubError as ex:
            if "release not found" in str(ex):
                return None
            raise
        return {
            "tag_name": data["tagName"],
            "draft": data["isDraft"],
            "prerelease": data["isPrerelease"],
            "assets": {a["name"]: {"size": a.get("size"), "digest": a.get("digest")} for a in data["assets"]},
        }

    def releases(self) -> list[dict]:
        """Every release of the repository, drafts included (a draft is only
        listed for a login that may write): tag_name, draft, prerelease, latest."""
        listed = self._json(
            "release", "list", "--repo", self.repository, "--limit", "10000",
            "--json", "tagName,isDraft,isPrerelease,isLatest",
        )
        return [
            {"tag_name": r["tagName"], "draft": r["isDraft"], "prerelease": r["isPrerelease"], "latest": r["isLatest"]}
            for r in listed
        ]

    def tag_names(self, prefix: str) -> list[str]:
        """The git tags that start with prefix, whether or not a release
        belongs to them."""
        out = self._gh("api", "--paginate", f"repos/{self.repository}/git/matching-refs/tags/{prefix}", "--jq", ".[].ref")
        return [line.removeprefix("refs/tags/") for line in out.splitlines() if line.strip()]

    def is_ancestor(self, older: str, newer: str) -> bool:
        """Whether the commit `newer` holds everything `older` does. Each is
        a tag or a commit."""
        status = self._gh("api", f"repos/{self.repository}/compare/{older}...{newer}?per_page=1", "--jq", ".status").strip()
        if status not in ("ahead", "identical", "behind", "diverged"):
            raise GitHubError(f"GitHub did not say how {older} and {newer} are related: {status!r}")
        return status in ("ahead", "identical")

    def download(self, tag: str, name: str, folder: Path) -> Path:
        """Fetches one asset of a release into folder; returns its path."""
        folder = Path(folder)
        folder.mkdir(parents=True, exist_ok=True)
        self._gh("release", "download", tag, "--repo", self.repository, "--pattern", name, "--dir", str(folder), "--clobber")
        path = folder / name
        if not path.exists():
            raise GitHubError(f"release {tag} has no asset {name}")
        return path

    # The three calls below change GitHub. Only release.py makes them, and
    # only inside the Release workflow.

    def create_draft(self, tag: str, title: str, notes_file: Path, target: str | None, files: Iterable[Path]) -> None:
        """Creates a draft release that holds the files. A draft is not
        public and has no tag yet; the tag is created when it is published."""
        args = ["release", "create", tag, "--repo", self.repository, "--draft", "--title", title, "--notes-file", str(notes_file)]
        if target:
            args += ["--target", target]
        self._gh(*args, *(str(f) for f in files))

    def publish(self, tag: str) -> None:
        """Publishes a draft as a full release and marks it Latest."""
        self._gh("release", "edit", tag, "--repo", self.repository, "--draft=false", "--prerelease=false", "--latest")

    def upload_replacing(self, tag: str, path: Path) -> None:
        """Uploads a file to a published release, replacing the asset of the
        same name (gh deletes the old one, then uploads)."""
        self._gh("release", "upload", tag, str(path), "--repo", self.repository, "--clobber")
