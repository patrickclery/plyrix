"""The README's explain, reject and remove docs, its troubleshooting guide and its known limits.

These hold the three sections to the commands as built and to the decisions behind them (D-18,
D-20, D-25, D-30, D-33, D-34, D-36), and hold every link in them to both slug rules.
"""

import re
from dataclasses import fields
from pathlib import Path

from plyrix import removal

ROOT = Path(__file__).resolve().parent.parent
README = ROOT / "README.md"
COMMANDS = "Explain, reject and remove"


def readme() -> str:
    return README.read_text(encoding="utf-8")


def section(heading: str) -> str:
    """The `##` section with this heading, up to the next `##`."""
    text = readme()
    start = text.index(f"\n## {heading}\n")
    end = text.find("\n## ", start + 1)
    return text[start : end if end != -1 else len(text)]


def subsection(heading: str, sub: str) -> str:
    """The `###` part of a section, up to the next `###`."""
    text = section(heading)
    start = text.index(f"\n### {sub}\n")
    end = text.find("\n### ", start + 1)
    return text[start : end if end != -1 else len(text)]


def exit_codes(heading: str, sub: str) -> set[int]:
    """The first column of a `### ... exit codes` table, as numbers."""
    table = subsection(heading, sub)
    return {int(code) for code in re.findall(r"^\| (\d+) \|", table, re.MULTILINE)}


def flat(text: str) -> str:
    return " ".join(text.split())


def test_each_new_command_has_its_exit_codes() -> None:
    assert exit_codes(COMMANDS, "Explain exit codes") == {0, 1, 2, 70, 75}
    assert exit_codes(COMMANDS, "Reject exit codes") == {0, 1, 2, 3, 70, 75}
    assert exit_codes(COMMANDS, "Remove exit codes") == {0, 1, 2, 3, 70, 75}


def test_the_audio_safety_claim_holds_for_remove() -> None:
    # plyrix remove takes files out of a folder with no audio when asked, so the README's first
    # safety claim names the automatic cleanup alone (WR-04).
    safety = flat(section("Audio safety"))
    assert "never in a folder left with no audio" not in safety
    assert "automatic cleanup after a rename never removes anything from a folder left" in safety
    assert "`plyrix remove` does, under the path you give it" in safety


def test_the_command_docs_state_their_limits() -> None:
    text = flat(section(COMMANDS))
    explain = flat(subsection(COMMANDS, "Explain"))
    reject = flat(subsection(COMMANDS, "Reject"))
    remove = flat(subsection(COMMANDS, "Remove"))

    assert "changes nothing" in explain
    assert "does not wait for a run" in explain
    assert "state database" in explain
    assert "as last committed" in explain
    assert "keyed by the audio file's path" in reject
    assert "renaming the track loses it" in reject or "renamed track loses" in reject
    # An edited file plyrix now treats as the user's keeps the id it came from (IN-02).
    assert "still blocks the LRCLIB row it came from and leaves your file in place" in reject
    assert "does not stop the next run writing the files again" in remove
    assert "`excludes`" in remove
    assert "excludes" in text


def test_the_command_docs_name_what_each_prints() -> None:
    reject = subsection(COMMANDS, "Reject")
    remove = subsection(COMMANDS, "Remove")
    explain = subsection(COMMANDS, "Explain")

    # The counts and lines reject and remove print are read from the dataclasses behind them.
    printed = {field.name for field in fields(removal.Removals)}
    assert printed == {field.name for field in fields(removal.Rejected)} - {"ids"}
    for name in printed:
        assert f"`{name}`" in remove, name
        assert f"`{name}`" in reject, name
    assert "`rejected`" in reject

    prefixes = ("tag", "search", "step", "candidate", "rejected", "verdict", "ledger", "sidecar")
    for prefix in prefixes:
        assert f"`{prefix}`" in explain, prefix


# The troubleshooting guide and the known-limitations page (D-33, D-34, D-36)

TROUBLESHOOTING = "Troubleshooting"
LIMITATIONS = "Known limitations"
COMMAND_NAMES = ("plyrix explain", "plyrix doctor", "plyrix health", "plyrix plex-check")
SYMPTOMS = ("no lyrics", "wrong lyrics", "plex", "jellyfin or navidrome", "watcher", "rename")
SIZE_OR_PERCENT = re.compile(r"\d\s?(KB|MB|GB|TB)\b|%")
IN_README_LINK = re.compile(r"\]\(#([^)]+)\)")


def github_slug(heading: str) -> str:
    """GitHub's anchor for a heading: lowercase, drop all but letters, digits, spaces, hyphens."""
    kept = re.sub(r"[^a-z0-9 -]", "", heading.lower())
    return kept.replace(" ", "-")


def site_slug(heading: str) -> str:
    """The site's anchor for a heading, copied from slugify in site/scripts/readme-pages.mjs."""
    lowered = re.sub(r"[`*_]", "", heading.lower())
    return re.sub(r"^-+|-+$", "", re.sub(r"[^a-z0-9]+", "-", lowered))


def headings() -> list[str]:
    """Every `##` to `######` heading in the README, outside fenced code."""
    found = []
    fenced = False
    for line in readme().splitlines():
        if line.startswith("```"):
            fenced = not fenced
        elif not fenced and (match := re.match(r"#{2,6}\s+(.*?)\s*#*\s*$", line)):
            found.append(match.group(1))
    return found


def link_works_everywhere(anchor: str) -> bool:
    """Whether some heading has anchor as its slug under both GitHub's rule and the site's."""
    return any(github_slug(h) == anchor == site_slug(h) for h in headings())


def entries(heading: str) -> dict[str, str]:
    """The `###` entries of a section, by heading."""
    parts = re.split(r"\n### ", section(heading))[1:]
    return {part.split("\n", 1)[0]: part for part in parts}


def test_troubleshooting_covers_every_symptom() -> None:
    found = entries(TROUBLESHOOTING)

    assert len(found) == 6
    for symptom in SYMPTOMS:
        matching = [heading for heading in found if symptom in heading.lower()]
        assert len(matching) == 1, symptom
    for heading, body in found.items():
        assert any(name in body for name in COMMAND_NAMES), heading
        assert IN_README_LINK.search(body), heading


def test_troubleshooting_names_every_skip_explain_prints() -> None:
    printed = set(re.findall(r'"skipped (\w+):', (ROOT / "src/plyrix/explain.py").read_text()))
    no_lyrics = next(
        body for heading, body in entries(TROUBLESHOOTING).items() if "No lyrics" in heading
    )

    assert "unreadable" in printed
    for skip in printed:
        assert f"`skipped {skip}`" in no_lyrics, skip


def test_dry_runs_claim_no_more_than_the_snapshot_gives() -> None:
    # The copy holds a shared lock while it is made, so a run starting then can still stop (IN-05).
    for sub in ("Reject", "Remove"):
        text = flat(subsection(COMMANDS, sub))
        assert "never waits for or stops a run" not in text, sub
        assert "takes no lasting lock" in text, sub


def test_removes_plex_queueing_is_the_real_runs() -> None:
    # Placed after the dry-run sentences, it must not read as part of them (IN-03).
    remove = flat(subsection(COMMANDS, "Remove"))
    assert "Without `--dry-run`, the albums remove took files from are queued" in remove


def test_known_limitations_link_and_copy_no_figure() -> None:
    text = section(LIMITATIONS)

    for anchor in ("#disk-space", "#servers", "#limits"):
        assert f"]({anchor})" in text, anchor
    assert SIZE_OR_PERCENT.findall(text) == []


def test_known_limitations_name_every_limit() -> None:
    text = flat(section(LIMITATIONS))

    for phrase in (
        "Linux",
        "ZFS",
        "embedded lyrics",
        "a folder left with no audio",
        "renamed track loses its rejection",
        "remove does not stop later runs",
        "Lidarr",
    ):
        assert phrase in text, phrase


def test_known_limitations_state_what_is_not_known() -> None:
    items = [flat(line) for line in section(LIMITATIONS).splitlines() if line.startswith("- ")]
    offset = [item for item in items if "[offset:]" in item]

    assert len(offset) == 1
    assert "not known" in offset[0]


def test_every_new_link_works_on_github_and_on_the_site() -> None:
    anchors = set()
    for heading in (COMMANDS, TROUBLESHOOTING, LIMITATIONS):
        anchors |= set(IN_README_LINK.findall(section(heading)))

    assert anchors
    broken = sorted(anchor for anchor in anchors if not link_works_everywhere(anchor))
    assert broken == []


def test_the_link_check_catches_an_apostrophe_heading() -> None:
    heading = "What Lidarr does with plyrix's sidecars"

    assert heading in headings()
    # GitHub drops the apostrophe and the site turns it into a hyphen, so no one anchor suits both.
    assert github_slug(heading) == "what-lidarr-does-with-plyrixs-sidecars"
    assert site_slug(heading) == "what-lidarr-does-with-plyrix-s-sidecars"
    assert not link_works_everywhere("what-lidarr-does-with-plyrixs-sidecars")
    assert not link_works_everywhere("what-lidarr-does-with-plyrix-s-sidecars")


def test_the_new_sections_sit_before_related_projects_and_the_footer_stays_last() -> None:
    text = readme()
    order = [
        text.index(f"\n## {name}\n")
        for name in (
            "Lidarr",
            COMMANDS,
            TROUBLESHOOTING,
            LIMITATIONS,
            "Related projects",
            "License",
        )
    ]

    assert order == sorted(order)
