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
    assert exit_codes(COMMANDS, "Remove exit codes") == {0, 2, 3, 70, 75}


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
    assert "does not stop the next run writing the files again" in remove
    assert "`excludes`" in remove
    assert "excludes" in text


def test_the_command_docs_name_what_each_prints() -> None:
    reject = subsection(COMMANDS, "Reject")
    remove = subsection(COMMANDS, "Remove")
    explain = subsection(COMMANDS, "Explain")

    # The counts and lines reject and remove print are read from the dataclasses behind them.
    printed = {field.name for field in fields(removal.Removed)}
    assert printed == {field.name for field in fields(removal.Rejected)} - {"ids"}
    for name in printed:
        assert f"`{name}`" in remove, name
        assert f"`{name}`" in reject, name
    assert "`rejected`" in reject

    prefixes = ("tag", "search", "step", "candidate", "rejected", "verdict", "ledger", "sidecar")
    for prefix in prefixes:
        assert f"`{prefix}`" in explain, prefix
