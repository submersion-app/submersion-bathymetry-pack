# Releases

How the lake pack is published, how to cut a release, and what to do when
something goes wrong. The format of what is published is in
[format.md](format.md); how a lake is built is in [pipeline.md](pipeline.md).

## The parts

```
catalogue/ (in git) ──check──> assemble ──> dated release  2026.12.28   (Latest)
   one file per lake                          manifest.json, outlines.geojson
        │                                          │
        │ names archives in                        └─mirror─> v0/manifest.json
        ▼                                                     (schema version 0)
archive stores  v0, v0-b, v0-c, store-...
   <id>-r<n>.pmtiles, written once, never changed
```

- **The catalogue** (`catalogue/`) is the source of truth: the sources, and
  one file per lake and per outline. It changes through pull requests only.
  See [catalogue/README.md](../catalogue/README.md).
- **Archive stores** are pre-releases that hold the archives. `v0`, `v0-b`
  and `v0-c` are the first three and take no more files. Every later upload
  is a store of its own, tagged `store-<something>`: created as a draft,
  filled with that upload's archives, published, and never touched again. A
  store is never marked Latest (a pre-release cannot be).
- **A dated release** is small: it holds `manifest.json` and
  `outlines.geojson`, assembled from the catalogue, and notes that say what
  changed. Its tag is the date, `YYYY.MM.DD`, then `.2`, `.3` for more on the
  same day. The newest one is marked Latest, so the app reads it at
  `releases/latest/download/manifest.json`.
- **The mirror**: each release also replaces `v0/manifest.json` with the same
  manifest in schema version 0 form. App builds that were installed before
  the dated releases read that address and accept version 0 only. It is the
  one step that edits a published release, and an input switches it off.

A file name never serves two different files. An archive whose content
changes gets the next revision (`<id>-r<n>.pmtiles`) in a new store, and the
old file stays. Nothing that any published manifest names is ever deleted.

## Cutting a release

A release publishes what is on `main`. Changes to the catalogue arrive as
pull requests, and CI checks each of them (see [CI](#ci)).

1. Merge the pull requests that should be in the release, and wait for CI on
   `main` to pass.
2. Optional, and recommended the first time: on the repository's Actions
   tab, choose **Release**, **Run workflow**, tick **Dry run**. It checks
   and assembles everything and publishes nothing. The run's summary names
   the tag it would use; its `release-files` artifact holds the manifest,
   the outlines, the notes and the `v0` form of the manifest.
3. Run **Release** again from `main` with **Dry run** unticked.
4. Check the result: the [releases page](https://github.com/submersion-app/submersion-bathymetry-pack/releases)
   shows the new release as Latest, with two files and notes.

The same from a terminal:

```sh
gh workflow run release.yml --repo submersion-app/submersion-bathymetry-pack --ref main -f dry_run=true
gh workflow run release.yml --repo submersion-app/submersion-bathymetry-pack --ref main
```

### What the workflow does

`pipeline/release.py`, in this order, stopping at the first thing that is
wrong:

1. Checks the catalogue (`check_catalogue.py`), then asks GitHub's release
   API whether every archive the catalogue names is published with the
   stated size and SHA-256. No archive is downloaded.
2. Picks the tag from today's date (UTC). A tag name that a draft or a
   bare git tag already uses is skipped. It stops if the commit does not
   hold the one the previous dated release was cut from: releasing it would
   take changes back.
3. Assembles `manifest.json` (schema version 1) and `outlines.geojson`, and
   writes the notes by comparing with the previous dated release: lakes
   added, updated and removed by country, new sources, totals, and every
   source's credit with its two links. Credits that do not fit on a
   releases page are linked instead. If no lake, outline or source
   changed, it stops: there is nothing to release. It also stops if the
   mirror would drop a lake that was published the old way: when
   `v0/manifest.json` is not a mirror and lists a lake, or a newer archive
   of one, that the catalogue does not have.
4. Creates the release as a draft holding the two files, and compares the
   size and SHA-256 GitHub reports for each with what was assembled.
5. Publishes the draft as a full release marked Latest.
6. Replaces `v0/manifest.json` (unless switched off) and reads back its
   checksum. A file that is already right is not uploaded again, and nothing
   is uploaded while GitHub cannot say what is there.

Nothing on GitHub changes before step 4, and nothing public before step 5.

### Inputs

| Input | Default | Meaning |
| --- | --- | --- |
| `dry_run` | off | Steps 1 to 3 only. Publishes nothing. May be run from any branch. |
| `mirror_v0` | on | Step 6. Untick it once no app build in use reads `v0/manifest.json`. |
| `mirror_only` | off | Publishes no release: repeats step 6 for the release that is marked Latest. It names the lakes that only `v0/manifest.json` listed, and does not stop for them. Needs `mirror_v0` ticked. |

A real release runs from `main` only. The script publishes only inside the
workflow; on a machine it does a dry run and nothing else:

```sh
python -m pip install -r requirements-release.txt
python pipeline/release.py --dry-run          # writes build/release/, changes nothing
```

## When a release fails

The run's log and summary say which step stopped and why.

To run again, always start a new run with **Run workflow**. **Re-run jobs**
on the failed run uses the commit that run had, without anything merged
since.

| It says | What happened | What to do |
| --- | --- | --- |
| a list of problems, then "nothing was published" | The catalogue failed a check, or an archive is not published as the catalogue states. | Fix the catalogue in a pull request (or publish the missing archive), then run again. |
| "nothing to release" | No lake, outline or source changed since the last release. | Nothing. To repair the mirror alone, use `mirror_only`. |
| "releasing it would take changes back" | The run used an older commit than the newest release, most often through **Re-run jobs**. Nothing was published. | Start a new run from `main`. |
| "lists lakes ... that the catalogue does not have" | A lake was published the old way after the catalogue was split. The mirror would drop it. | Add it to the catalogue, see [Before the first dated release](#before-the-first-dated-release). To drop it on purpose, run with `mirror_v0` unticked, then with `mirror_only` ticked. |
| "release v0 is missing" | The pre-release `v0` is gone, and with it the archives that lakes name. | Find out why on the releases page. A release can only be cut once the archives are back. |
| "release v0 has no manifest.json" | An earlier mirror failed and left the address empty, or someone deleted the file. | Run with `mirror_only` ticked, which puts it back. Before the first dated release there is nothing to put back from: run with `mirror_v0` unticked, and find out why it is missing. |
| "is not a manifest of the pack" or "cannot be read" | Someone replaced the `manifest.json` of the release it names. | For `v0`: run with `mirror_only` ticked. For a dated release: check out its tag, run `python pipeline/assemble.py --release <tag> --out build/release`, which writes the same file again, and put it back on the releases page. |
| "the draft ... was not published" | The upload of the two files went wrong, or could not be checked. Nothing public changed. | Delete the draft on the releases page, if there is one, and run again. |
| "published but is not shown as ... Latest" | The release is public, but GitHub does not show it as Latest. | Open the release, choose **Edit**, tick **Set as the latest release**. Then run with `mirror_only`. |
| "publishing ... did not finish cleanly" | GitHub did not answer while the draft was being published, so the script cannot tell whether it is public. | Look at the releases page. If the release is there as Latest, run with `mirror_only`. If it is still a draft, delete the draft and run again. |
| "was uploaded but could not be checked" | The new `v0/manifest.json` was uploaded, but GitHub could not be read afterwards. | Open `releases/download/v0/manifest.json` in a browser. If it does not name the new release, run with `mirror_only`. |
| "could not be compared" | `mirror_only` could not read the old `v0/manifest.json`, so it does not name the lakes that only that file listed. The repair goes on. | Nothing, if no lake was published the old way since the last release. Otherwise see that the catalogue has it. |
| "the notes have ... characters" | The notes are too long for a releases page even at their shortest. Nothing was published. | Look at `notes.md` in the run's `release-files`, and shorten what fills it in `pipeline/release_notes.py`. |
| "could not be looked at" | GitHub did not say what `v0/manifest.json` is, so nothing was uploaded over it. | Run with `mirror_only` ticked once GitHub answers again. |
| nothing: the run was cancelled, or reached its 30 minutes | It can have stopped at any step. | Look at the releases page. Delete a draft of that day and run again. If the release is there as Latest, run with `mirror_only`. |
| "is published and Latest, but the mirror failed" | The release is fine. `v0/manifest.json` may be missing or old. | Run again with `mirror_only` ticked. Do this soon: while the file is missing, older app builds cannot refresh their lake list. |

A draft left behind by a failed run is harmless: it is not public and has no
tag. While it is there its tag name counts as used, and the next run takes
the next number of the day. Once it is deleted, the name is free again.

## Rolling back

To take a release back, mark the previous dated release as Latest: open it
on the releases page, **Edit**, tick **Set as the latest release**. Then run
**Release** with `mirror_only` ticked, so `v0/manifest.json` follows.

Then fix the catalogue (revert the pull request) and cut a new release. Do
not delete the release that was rolled back, and do not delete any archive.

What users see: a lake that was updated in the rolled-back release shows as
outdated on devices that already downloaded the newer copy, until the next
release names it again. A lake that was added in it disappears from the list
on the next refresh; a copy taken offline stays on the device.

## CI

`.github/workflows/ci.yml` runs on every pull request and on `main`:

| Check | Proves |
| --- | --- |
| `Tests` | The unit tests pass. No network. |
| `Catalogue check` | The catalogue passes the checker, every archive it names is published with the stated size and SHA-256, and the manifest assembles. |
| `Rotsee rebuild equals the published archive` | A build on a runner still gives the published `ch-rotsee-r3.pmtiles`, byte for byte. |

To run the same checks on a machine:

```sh
python -m pip install -r requirements-dev.txt
python -m pytest
python pipeline/check_catalogue.py --network
```

## Repository settings

These are settings of the repository, set by its owner and not by any
script here.

1. **Protect `main`.** Require a pull request, and require these status
   checks to pass: `Tests`, `Catalogue check`,
   `Rotsee rebuild equals the published archive`. With that, nothing reaches
   a release that CI has not checked.
2. **Protect the release tags.** A tag ruleset (Settings, Rules, Rulesets,
   New tag ruleset) with the patterns `20*`, `store-*` and `v0*`:
   - **Restrict updates** and **Restrict deletions**: safe to switch on at
     once. No workflow moves or deletes a tag, and a published tag then
     stays where it is.
   - Leave **Restrict creations** off. It would turn "no release from a
     laptop" from a convention into a rule, but it would stop the Release
     workflow too: the workflow creates the tag with its own token, whoever
     started the run, and GitHub's documentation does not list that token
     among the possible bypass entries (roles, teams, GitHub Apps and
     Dependabot). So creating a tag stays open to anyone with the Maintain
     role. Two ways around it can be added later: a GitHub App on the bypass
     list whose token the workflow uses, or the admin role on the list, with
     an admin creating each tag by hand and `release.py` changed to publish
     onto a tag that exists.
3. **Immutable releases** (Settings, General, Releases) are optional. With
   them on, the files and the tag of every release published from then on
   are locked. The design does not depend on it, and it fits: stores and
   dated releases are never edited after they are published. Releases
   published before the switch stay editable, so the `v0` mirror keeps
   working; confirm that on the first release after switching it on, or
   untick `mirror_v0` first.
4. **Workflow permissions** can stay at the default, read-only. The Release
   workflow asks for write access to contents itself.

## Before the first dated release

The catalogue was split from `v0/manifest.json` as it was on 2026-12-22. If
a lake was published the old way since then (`make_manifest.py` and
`publish.py`), the catalogue does not have it, and the mirror would drop it
from `v0/manifest.json`. Check before releasing:

```sh
python pipeline/split_manifest.py --compare
```

The only differences it may report are 14 lines that end in "the entry
differs in countries", for the border lakes that got that list after the
split: `at-donau-aschach`, `at-donau-jochenstein`, `at-donau-wien-ost`,
`ch-bodensee`, `ch-lacleman`, `ch-lagomaggiore`,
`de-mv-grosser-mutzelburger-see`, `de-mv-schlosssee-28008`,
`fi-immalanjarvi-041921001000`, `fi-simpelejarvi-030211003000`,
`no-coadgejavri-1036`, `no-polmakvannet-2274`, `no-vaggatem-2441` and
`no-varaldsjoen-360`. A line that names another field, also for one of these
lakes, is a difference to look into. The Release workflow stops by itself
when a lake or a newer archive is missing from the catalogue; the command
also finds smaller differences, such as a corrected water level or outline.

After the first dated release, do not publish with `make_manifest.py` and
`publish.py` any more: they would overwrite `v0/manifest.json` from a local
folder, and the next release would stop, because the catalogue does not know
what they published. Until the command that adds a lake to the catalogue
exists, lakes are added by a pull request that adds the lake's two catalogue
files after its archive was published in a new store.

The first assembled `outlines.geojson` holds the same outlines as
`outlines-r7.geojson` in another order (sorted by id). Its checksum differs,
so each device downloads the outlines once more (13.7 MB).

## Switching the mirror off for good

Once no app build in use reads `releases/download/v0/manifest.json`, run
releases with `mirror_v0` unticked, or change its default in
`.github/workflows/release.yml`. The file then stays as the last release
left it. The archives in `v0`, `v0-b` and `v0-c` stay for good: every
manifest names them.
