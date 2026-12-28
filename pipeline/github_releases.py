"""The releases of the pack repository, through the GitHub CLI (gh).

Everything that talks to GitHub goes through the GitHub class, so the
checker and the release script can be tested with a stand-in and never
reach the network in a test. gh reads its login from the machine (gh auth
login) or, in a workflow, from GH_TOKEN.
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable

Runner = Callable[[list[str]], tuple[int, str, str]]


class GitHubError(Exception):
    """gh failed, or answered something that cannot be used."""


def run_gh(args: list[str]) -> tuple[int, str, str]:
    """Runs gh with these arguments: (exit code, standard output, standard error)."""
    try:
        done = subprocess.run(["gh", *args], capture_output=True, text=True, encoding="utf-8")
    except FileNotFoundError as ex:
        raise GitHubError("the GitHub CLI (gh) is not installed; see https://cli.github.com") from ex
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
