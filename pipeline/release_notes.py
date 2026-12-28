"""Write a release's notes by comparing its manifest with the previous one.

The notes say what a reader of the releases page wants to know: how large
the pack is, which lakes were added, updated or removed (by country), which
sources are new, and every source's credit with its two links, which the
licences ask to be shown wherever the data is offered. Credits that do not
fit are linked instead: the release's manifest.json holds every one.

Pure functions: two manifests in, Markdown out.
"""

from __future__ import annotations

# GitHub takes 125,000 characters at most. A list is cut after 40 names for
# each country; the heading still gives the full count. Notes that are too
# long even so are written again with fewer names, and last with a link to
# the credits. A credit is never shortened.
MAX_CHARACTERS = 120_000
NAMES_PER_COUNTRY = (40, 10, 3, 0)
REPOSITORY_URL = "https://github.com/submersion-app/submersion-bathymetry-pack"
MANIFEST_URL = f"{REPOSITORY_URL}/releases/latest/download/manifest.json"


def _outlines_changed(previous: dict, current: dict) -> bool:
    return (previous.get("outlines") or {}).get("sha256") != current["outlines"]["sha256"]


def _by_id(items: list[dict]) -> dict[str, dict]:
    return {item["id"]: item for item in items}


def changed(previous: dict | None, current: dict) -> bool:
    """Whether the lakes, the sources or the outlines differ: the things a
    release is for. The order they are listed in is not one of them."""
    if previous is None:
        return True
    return (
        _by_id(previous["waters"]) != _by_id(current["waters"])
        or _by_id(previous["sources"]) != _by_id(current["sources"])
        or _outlines_changed(previous, current)
    )


def _size(count: int) -> str:
    for unit, factor in (("GB", 1e9), ("MB", 1e6), ("kB", 1e3)):
        if count >= factor:
            return f"{count / factor:.{2 if unit == 'GB' else 1}f} {unit}"
    return f"{count} bytes"


def _plural(count: int, word: str) -> str:
    if count == 1:
        return f"1 {word}"
    return f"{count:,} {'countries' if word == 'country' else word + 's'}"


def _by_country(waters: list[dict], limit: int) -> list[str]:
    """One line per country: the lakes' names, cut after `limit`."""
    groups: dict[str, list[str]] = {}
    for water in sorted(waters, key=lambda w: (w["country"], w["name"].casefold(), w["id"])):
        groups.setdefault(water["country"], []).append(water["name"])
    lines = []
    for country, names in groups.items():
        shown = ", ".join(names[:limit]) if limit else _plural(len(names), "lake")
        more = f", and {len(names) - limit:,} more" if limit and len(names) > limit else ""
        lines.append(f"- **{country}**: {shown}{more}")
    return lines


def _credit(source: dict) -> str:
    # The licence line can hold brackets and links of its own, so it is not used as link text.
    return (
        f"- **{source['name']}**: {source['attribution']}. Licence: {source['license']} "
        f"([licence text]({source['licenseUrl']}), [data set]({source['url']}))."
    )


def _credits(current: dict, in_full: bool) -> list[str]:
    if in_full:
        return [_credit(source) for source in current["sources"]]
    tag = current["release"]
    return [
        f"The credits of the {_plural(len(current['sources']), 'source')} are too long for this page. Each one, with the links "
        f"to its licence text and its data set, is under `sources` in this release's "
        f"[`manifest.json`]({REPOSITORY_URL}/releases/download/{tag}/manifest.json), and can be read in "
        f"[`catalogue/sources.json`]({REPOSITORY_URL}/blob/{tag}/catalogue/sources.json)."
    ]


def _section(title: str, waters: list[dict], limit: int) -> list[str]:
    return [f"### {title} ({len(waters):,})", "", *_by_country(waters, limit), ""] if waters else []


def _changes(previous: dict, current: dict, limit: int) -> list[str]:
    before, after = _by_id(previous["waters"]), _by_id(current["waters"])
    added = [after[i] for i in after if i not in before]
    removed = [before[i] for i in before if i not in after]
    both = [i for i in after if i in before and after[i] != before[i]]
    updated = [after[i] for i in both if after[i]["asset"]["sha256"] != before[i]["asset"]["sha256"]]
    details = [after[i] for i in both if after[i]["asset"]["sha256"] == before[i]["asset"]["sha256"]]

    old_sources, new_sources = _by_id(previous["sources"]), _by_id(current["sources"])
    lines = [f"## Changes since {previous['release']}", ""]
    if not changed(previous, current):
        return [*lines, "No lake, outline or source changed.", ""]
    lines += _section("Added", added, limit)
    lines += _section("Updated", updated, limit)
    lines += _section("Details changed", details, limit)
    lines += _section("Removed", removed, limit)
    for title, sources in (
        ("New sources", [s for i, s in new_sources.items() if i not in old_sources]),
        ("Sources with a changed credit", [s for i, s in new_sources.items() if i in old_sources and s != old_sources[i]]),
        ("Sources no longer used", [s for i, s in old_sources.items() if i not in new_sources]),
    ):
        if sources:
            lines += [f"### {title}", "", *(f"- {s['name']}" for s in sources), ""]
    if _outlines_changed(previous, current) and not added and not removed:
        lines += ["### Outlines", "", "The outline of at least one lake was corrected. The app downloads the outlines file again.", ""]
    if updated:
        lines += [
            "An updated lake has a new archive under a new file name. The app downloads it again;"
            " the old file stays where it is.",
            "",
        ]
    return lines


def write(previous: dict | None, current: dict) -> str:
    """The notes of the release whose manifest is `current`. Whether they
    fit into MAX_CHARACTERS even at their shortest is for the caller to see."""
    for credits_in_full in (True, False):
        for limit in NAMES_PER_COUNTRY:
            notes = _write(previous, current, limit, credits_in_full)
            if len(notes) <= MAX_CHARACTERS:
                return notes
    return notes


def _write(previous: dict | None, current: dict, limit: int, credits_in_full: bool) -> str:
    waters = current["waters"]
    countries: dict[str, int] = {}
    for water in waters:
        countries[water["country"]] = countries.get(water["country"], 0) + 1
    total = sum(w["asset"]["size"] for w in waters)
    lines = [
        f"{_plural(len(waters), 'lake')} in {_plural(len(countries), 'country')}, "
        f"from {_plural(len(current['sources']), 'source')}; {_size(total)} of archives.",
        "",
        f"The app reads [`releases/latest/download/manifest.json`]({MANIFEST_URL}), which is this release "
        "while it is marked Latest. The manifest and `outlines.geojson` are attached here; the archives "
        "they name stay in the archive stores and are never changed.",
        "",
    ]
    if previous is None:
        lines += [
            "## Changes",
            "",
            "This is the first dated release. It carries over the lakes that were published at the `v0` "
            "pre-release. From here on each release lists what changed since the one before.",
            "",
        ]
    else:
        lines += _changes(previous, current, limit)
    lines += ["## Lakes by country", "", "| Country | Lakes |", "| --- | ---: |"]
    lines += [f"| {country} | {count:,} |" for country, count in sorted(countries.items())]
    lines += [
        "",
        "## Sources and credits",
        "",
        "Every source keeps its own licence, and its credit has to be shown wherever its data is.",
        "",
        *_credits(current, credits_in_full),
        "",
    ]
    return "\n".join(lines)
