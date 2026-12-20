"""Hold public text to the publishing rules, through the one checker publish-check also runs.

scripts/check_public_text.py is loaded from its file, so the tests, the gate, CI and the
external-repo checks share one rule set (D-03 to D-06, PUB-03).
"""

import importlib
import importlib.util
import math
import re
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

from test_lyric_leak import TIMESTAMPED_LINE

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "check_public_text.py"


def load_checker() -> ModuleType:
    spec = importlib.util.spec_from_file_location("check_public_text", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


checker = load_checker()


def rules(text: str, html: bool = False) -> list[str]:
    return [problem.rule for problem in checker.check_text(text, html_mode=html)]


def test_the_lyric_pattern_is_the_leak_tests_pattern() -> None:
    assert checker.TIMESTAMPED_LINE.pattern == TIMESTAMPED_LINE.pattern


@pytest.mark.parametrize(
    "line", ["[00:12.34] some words", "  [1:02] words", "[03:04:567] words", "[12:00]"]
)
def test_a_timestamped_line_is_flagged(line: str) -> None:
    assert rules(line) == ["lyric-line"]


def test_a_placeholder_line_and_prose_brackets_pass() -> None:
    assert rules("[00:01.00] placeholder line 1") == []
    assert rules("see [the docs](x) and [12 tracks]") == []


@pytest.mark.parametrize(
    "line",
    ["a 78.8 GB download", "about 79 GB", "a 489.6 GB peak", "about 489.6GB", "a 307 MB image"],
)
def test_an_allowed_number_passes(line: str) -> None:
    assert rules(line) == []


@pytest.mark.parametrize("line", ["12,345 tracks", "42.4% right", "needs 999 GB", "a 7 TB disk"])
def test_an_unlisted_number_is_flagged(line: str) -> None:
    assert rules(line) == ["number"]


# 05-06 decision C: nothing measured on the maintainer's library is public. These are the
# figures the allow-list used to hold: coverage, adoption agreement, precision and recall.
LIBRARY_FIGURES = [
    "22,169",
    "14,416",
    "65.0%",
    "2,577",
    "3,084",
    "1,323",
    "11,669",
    "2,747",
    "99.0%",
    "95%",
    "97.5%",
    "94.2%",
    "98.9%",
    "96.5%",
    "10%",
    "72.7%",
]


@pytest.mark.parametrize("value", LIBRARY_FIGURES)
def test_no_library_figure_is_allowed(value: str) -> None:
    assert value not in checker.ALLOWED
    assert rules(f"plyrix got {value} on one library") == ["number"]


def test_numbers_inside_urls_and_plain_digits_are_not_counted() -> None:
    assert rules("https://example.invalid/a%20b?x=1,000 and 1000 tracks and 16K records") == []


def test_every_allowed_number_has_a_source() -> None:
    assert checker.ALLOWED
    for value, source in checker.ALLOWED.items():
        assert source.strip(), value
        if source.startswith("behaviour constant: "):
            continue
        if "04-DISK-MEASURE.md" in source:
            assert re.search(r"measured \d{4}-\d{2}-\d{2}\b", source), value
            continue
        if "999.1-CONTEXT.md" in source:
            assert SOURCE_NOTE.search(source), value
            continue
        if "999.1-CLASSIC-MEASURE.md" in source:
            assert re.search(r"measured \d{4}-\d{2}-\d{2}\b", source), value
            continue
        assert "04-RESULTS.md" in source, value
        assert "evidence/04-0" in source, value


def test_every_behaviour_constant_names_a_real_code_constant() -> None:
    constants = [
        source.removeprefix("behaviour constant: ").split(",")[0]
        for source in checker.ALLOWED.values()
        if source.startswith("behaviour constant: ")
    ]
    assert constants
    for dotted in constants:
        module_name, _, attribute = dotted.rpartition(".")
        module = importlib.import_module(module_name)
        assert hasattr(module, attribute), dotted


def test_the_behaviour_constants_state_what_the_code_does() -> None:
    import plyrix.doctor
    import plyrix.dumps

    assert plyrix.dumps.PROBE_BYTES == 64 * 1024
    assert plyrix.doctor.INDEX_ALLOWANCE_BYTES == 3 * 10**9


def measured_gb(label: str) -> float:
    """Read one measured figure, in GB, from the ALLOWED entry sourced to 04-DISK-MEASURE.md."""
    found = [
        float(value.split()[0])
        for value, source in checker.ALLOWED.items()
        if "04-DISK-MEASURE.md" in source and source.endswith(f", {label}") and value.endswith("GB")
    ]
    assert len(found) == 1, label
    return found[0]


def test_doctors_first_load_is_the_measured_peak_rounded_up() -> None:
    import plyrix.doctor

    peak = measured_gb("first-load peak, apparent")
    assert plyrix.doctor.FULL_FIRST_LOAD_BYTES == math.ceil(peak / 10) * 10 * 10**9
    assert plyrix.doctor.FULL_FIRST_LOAD_BYTES % (10 * 10**9) == 0
    assert plyrix.doctor.FULL_FIRST_LOAD_BYTES >= peak * 10**9


def test_doctors_download_cap_is_the_measured_download_rounded_down() -> None:
    import plyrix.doctor

    assert plyrix.doctor.FULL_DOWNLOAD_BYTES == math.floor(measured_gb("download")) * 10**9


def classic_gb(label: str) -> float:
    """Read one classic or full dump figure, in GB, from an entry sourced to a 999.1 record."""
    found = [
        float(value.split()[0])
        for value, source in checker.ALLOWED.items()
        if "999.1-" in source and source.endswith(f", {label}") and value.endswith("GB")
    ]
    assert len(found) == 1, label
    return found[0]


def test_classic_first_load_is_the_registered_peak_rounded_up() -> None:
    import plyrix.doctor

    peak = classic_gb("classic first-load peak, apparent")
    assert plyrix.doctor.CLASSIC_FIRST_LOAD_BYTES == math.ceil(peak / 10) * 10 * 10**9
    assert plyrix.doctor.CLASSIC_FIRST_LOAD_BYTES >= peak * 10**9


def test_classic_download_cap_is_its_download_rounded_down() -> None:
    import plyrix.doctor

    assert (
        plyrix.doctor.CLASSIC_DOWNLOAD_BYTES == math.floor(classic_gb("classic download")) * 10**9
    )


def test_every_doctor_constant_in_the_allow_list_is_its_value() -> None:
    import plyrix.doctor

    stated = {
        "plyrix.doctor.FULL_FIRST_LOAD_BYTES": plyrix.doctor.FULL_FIRST_LOAD_BYTES,
        "plyrix.doctor.FULL_DOWNLOAD_BYTES": plyrix.doctor.FULL_DOWNLOAD_BYTES,
        "plyrix.doctor.INDEX_ALLOWANCE_BYTES": plyrix.doctor.INDEX_ALLOWANCE_BYTES,
        "plyrix.doctor.CLASSIC_FIRST_LOAD_BYTES": plyrix.doctor.CLASSIC_FIRST_LOAD_BYTES,
        "plyrix.doctor.CLASSIC_DOWNLOAD_BYTES": plyrix.doctor.CLASSIC_DOWNLOAD_BYTES,
    }
    for value, source in checker.ALLOWED.items():
        name = source.removeprefix("behaviour constant: ").split(",")[0]
        if source.startswith("behaviour constant: ") and name in stated:
            assert float(value.split()[0]) * 10**9 == stated[name], value


@pytest.mark.parametrize(
    "line",
    [
        "fetches from Genius",
        "like beets does",
        "LyricFind too",
        "via MUSIXMATCH",
        "Tubifarry users",
        "mediafile and mutagen",
        "turn on Find Lyrics",
    ],
)
def test_other_sources_and_tools_are_flagged(line: str) -> None:
    assert set(rules(line)) == {"name"}


def test_lrclib_and_lrcget_pass() -> None:
    assert rules("LRCLIB serves the lyrics; lrcget is the GUI option.") == []


@pytest.mark.parametrize(
    "line",
    [
        "No other tool does this.",
        "There is no existing tool for it.",
        "plyrix is the only tool that writes sidecars.",
        "Nothing else does this.",
    ],
)
def test_uniqueness_claims_are_flagged(line: str) -> None:
    assert "uniqueness" in rules(line)


def test_html_mode_strips_script_style_and_tags() -> None:
    page = (
        "<html><head><style>.x{width:42.4%}</style><script>var n='12,345';</script></head>"
        "<body><p>a 78.8 GB download</p><p>[00:12.34] words</p></body></html>"
    )
    assert rules(page, html=True) == ["lyric-line"]
    assert "number" in rules("<p>42.4% right</p>", html=True)


def run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )


def test_the_cli_reports_each_problem_and_exits_1(tmp_path: Path) -> None:
    folder = tmp_path / "docs"
    folder.mkdir()
    (folder / "a.md").write_text("clean\n42.4% right\n", encoding="utf-8")
    (folder / "b.mdx").write_text("ok\n", encoding="utf-8")
    result = run_cli(str(folder))
    assert result.returncode == 1
    assert result.stdout.strip().endswith("a.md:2: number: 42.4% in: 42.4% right")
    assert len(result.stdout.strip().splitlines()) == 1


def test_the_cli_exits_0_on_clean_files(tmp_path: Path) -> None:
    path = tmp_path / "clean.md"
    path.write_text("a 78.8 GB dump, measured 2026-12-15\n", encoding="utf-8")
    assert run_cli(str(path)).returncode == 0


def test_the_cli_refuses_a_bad_flag() -> None:
    assert run_cli("--bogus").returncode == 2


def test_a_missing_path_is_a_problem(tmp_path: Path) -> None:
    assert [p.rule for p in checker.check([tmp_path / "nope.md"])] == ["missing"]


def test_every_default_path_exists() -> None:
    for name in checker.DEFAULT_PATHS:
        assert (ROOT / name).exists(), name


def test_public_docs_pass() -> None:
    problems = checker.check(list(checker.DEFAULT_PATHS))
    assert problems == [], "\n".join(str(p) for p in problems)


def test_the_governance_docs_pass() -> None:
    names = [n for n in checker.DEFAULT_PATHS if n != "README.md"]
    problems = checker.check(names)
    assert problems == [], "\n".join(str(p) for p in problems)


# The README itself (PUB-01, PUB-03, PUB-06, PUB-11, D-12 to D-15, D-24)

README = ROOT / "README.md"
LEAD = (
    "Why rely on lyrics services that track your metadata? "
    "LRCLIB publishes its whole lyrics database as a free download, so you can host it yourself."
)
ANY_SERVER = (
    "plyrix isn't tied to one music server. It writes plain lyric files beside your tracks, "
    "which Plex, Navidrome and Jellyfin all read."
)
SOURCE_NOTE = re.compile(r"\b(?:measured|read|computed) \d{4}-\d{2}-\d{2}", re.IGNORECASE)


def readme() -> str:
    return README.read_text(encoding="utf-8")


def blocks(text: str) -> list[str]:
    """Paragraphs and tables, split on blank lines, with fenced code left out."""
    found: list[str] = []
    current: list[str] = []
    fenced = False
    for line in text.splitlines():
        if line.startswith("```"):
            fenced = not fenced
            continue
        if fenced:
            continue
        if line.strip():
            current.append(line)
        elif current:
            found.append("\n".join(current))
            current = []
    if current:
        found.append("\n".join(current))
    return found


def section(heading: str) -> str:
    text = readme()
    start = text.index(f"\n## {heading}\n")
    end = text.find("\n## ", start + 1)
    return text[start : end if end != -1 else len(text)]


def measured_values() -> set[str]:
    return {
        value
        for value, source in checker.ALLOWED.items()
        if not source.startswith("behaviour constant: ")
    }


def unsourced_blocks(text: str) -> list[str]:
    """Blocks holding a measured number with no dated source note in reach.

    A paragraph needs the note itself. A table may carry it, or have it on the line before or
    after it, as its title line or note line.
    """
    found = blocks(text)
    measured = measured_values()
    problems = []
    for index, block in enumerate(found):
        if not any(value in measured for value in checker.numbers(block)):
            continue
        reach = [block]
        if all(line.startswith("|") for line in block.splitlines()):
            reach += found[max(index - 1, 0) : index] + found[index + 1 : index + 2]
        if not any(SOURCE_NOTE.search(part) for part in reach):
            problems.append(block[:120])
    return problems


def test_the_readme_opens_with_the_lockup_and_the_lead() -> None:
    lines = readme().splitlines()
    assert lines[0] == "# plyrix"
    assert lines[1] == ""
    assert lines[2:7] == [
        "<picture>",
        '  <source media="(prefers-color-scheme: dark)" srcset="assets/brand/lockup-dark.svg">',
        '  <img src="assets/brand/lockup.svg" alt="plyrix">',
        "</picture>",
        "",
    ]
    assert lines[7] == LEAD
    assert "PLYRIX-TEXT-HEADER" not in readme()
    for name in ("lockup.svg", "lockup-dark.svg"):
        assert (ROOT / "assets" / "brand" / name).is_file()


def test_the_readme_states_its_scope_and_drops_the_banner() -> None:
    text = readme()
    assert "Tested on ZFS on Linux only" in blocks(text)[3]
    assert "pre-release" not in text.lower()
    assert "## Example: a retry pass" not in text


def test_the_readme_says_users_download_the_dump_and_holds_no_library_figures() -> None:
    text = readme()
    lead = " ".join(blocks(text)[3].split())
    assert "ships no lyrics and no data" in lead
    assert "you download LRCLIB's database dump yourself" in lead
    assert "https://lrclib.net/db-dumps" in lead
    assert "\n## Results\n" not in text
    for word in ["precision", "wilson", "labelled sample", "archive folder"]:
        assert word not in text.lower(), word


def test_every_measured_number_has_a_dated_source_note() -> None:
    assert unsourced_blocks(readme()) == []


def test_the_source_note_rule_control() -> None:
    text = "Peaks at 489.6 GB.\n\n| a | b |\n|---|---|\n| x | 78.8 GB |\n"
    assert len(unsourced_blocks(text)) == 2
    sourced = (
        "Peaks at 489.6 GB, measured 2026-12-15.\n\n"
        "| a |\n|---|\n| 78.8 GB |\n\nMeasured 2026-12-15."
    )
    assert unsourced_blocks(sourced) == []
    for note in ("read 2026-12-20", "computed 2026-12-20"):
        assert unsourced_blocks(f"Unpacked, 147.1 GB, {note}.") == []
    assert len(unsourced_blocks("Unpacked, 147.1 GB.")) == 1
    assert len(unsourced_blocks("Unpacked, 147.1 GB, read last week.")) == 1
    # A source that cites a 999.1 record with no dated note is refused by the registry rule.
    assert SOURCE_NOTE.search("999.1-CONTEXT.md research, classic download") is None


def flat(text: str) -> str:
    return " ".join(text.split())


def readme_warning() -> str:
    """Return the text of the README's `> [!WARNING]` block, after its marker and emoji."""
    lines = readme().splitlines()
    start = lines.index("> [!WARNING]") + 1
    quoted = []
    for line in lines[start:]:
        if not line.startswith(">"):
            break
        quoted.append(line.removeprefix(">").strip())
    return flat(" ".join(quoted)).removeprefix("\N{WARNING SIGN}\N{VARIATION SELECTOR-16}").strip()


def disk_space_blocks() -> list[str]:
    text = readme()
    return blocks(text[text.index("### Disk space") : text.index("### Quickstart")])


def test_the_readme_and_the_site_lead_with_classic() -> None:
    warning = readme_warning()
    for fact in ("Classic", "33.9 GB", "147.1 GB", "LRCLIB_DUMP_VARIANT", "measured 2026-12-20"):
        assert fact in warning, fact
    assert "plyrix is for people with a lot of disk space" in warning
    assert f"{classic_gb('classic first-load peak, apparent')} GB" in warning
    # Classic's peak was measured, so nothing in the warning calls it computed.
    assert "computed" not in warning and "not yet measured" not in warning
    assert "measured 2026-12-15" in warning and "Full" in warning
    table = disk_space_blocks()[2].splitlines()
    assert table[0].startswith("| What")
    assert "33.9 GB" in table[2]
    assert "147.1 GB" in flat(" ".join(table))
    assert "183.4 GB" in flat(" ".join(table))


def test_the_full_note_follows_the_disk_space_table() -> None:
    found = disk_space_blocks()
    assert found[2].startswith("| What")
    assert "measured 2026-12-20" in found[3] and "read 2026-12-20" in found[3]
    assert "recordsize=16K" in found[3] and "recordsize=128K" in found[3]
    assert "computed" not in found[3]
    note = flat(found[4])
    for fact in (
        "LRCLIB_DUMP_VARIANT=full",
        "78.8 GB",
        "408.4 GB",
        "489.6 GB",
        "revision history",
        "Lyricsfile",
        "uses none of that today",
        "already on Full stays on Full",
    ):
        assert fact in note, fact


def test_the_site_warning_is_the_readmes() -> None:
    page = (ROOT / "site" / "src" / "content" / "docs" / "index.mdx").read_text(encoding="utf-8")
    aside = re.search(r"<Aside type=\"caution\"[^>]*>(.*?)</Aside>", page, re.DOTALL)
    assert aside is not None
    assert flat(aside.group(1)) == readme_warning()


def test_the_update_section_covers_both_editions() -> None:
    text = flat(section("Keeping LRCLIB current"))
    for fact in ("Classic", "Full", "33.9 GB", "78.8 GB", "LRCLIB_DUMP_VARIANT"):
        assert fact in text, fact
    assert "about 79 GB" not in text


def test_related_projects_names_exactly_lrclib_and_lrcget() -> None:
    links = re.findall(r"https?://[^\s)>\]]+", section("Related projects"))
    assert links == [
        "https://github.com/tranxuanthang/lrclib",
        "https://github.com/tranxuanthang/lrcget",
    ]


def test_credits_name_lrclib_its_licence_and_the_dump_stance() -> None:
    text = " ".join(section("Credits").split())
    assert "LRCLIB and its contributors" in text
    assert "MIT" in text
    assert "builds it from source" in text and "doesn't link it" in text
    assert "never bundles or mirrors the dump" in text


def test_lyrics_and_legal_gives_the_stance_and_the_routes() -> None:
    text = " ".join(section("Lyrics and legal").split())
    assert "ships no lyrics" in text
    assert "https://lrclib.net/db-dumps" in text
    assert "doesn't redistribute" in text
    assert "LRCLIB's terms" not in text
    assert "GitHub issue" in text
    assert "https://github.com/patrickclery/plyrix/security/advisories/new" in text
    assert "takedown" not in text.lower()


CHECKED = re.compile(r"checked \d{4}-\d{2}-\d{2}")


def statement_items(lines: list[str], label: str) -> tuple[str, list[str]] | None:
    """The line that opens a part of the licence statement, and the list items under it."""
    start = next((i for i, line in enumerate(lines) if line.startswith(label)), None)
    if start is None:
        return None
    items: list[str] = []
    for line in lines[start + 1 :]:
        if line.startswith("- "):
            items.append(line[2:].strip())
        elif line.startswith("  ") and items:
            items[-1] += " " + line.strip()
        elif line.strip() or items:
            break
    return lines[start], [" ".join(item.split()) for item in items]


def licence_statement_problems(text: str) -> list[str]:
    """What is missing from the dated known and not-known statement (D-35, DOC-02)."""
    lines = text.splitlines()
    problems = []
    for label, needle in (("What is known", "MIT"), ("What is not known", "llms.txt")):
        part = statement_items(lines, label)
        if part is None:
            problems.append(f"no {label!r} part")
            continue
        heading, items = part
        if not CHECKED.search(heading):
            problems.append(f"{label!r} has no check date")
        if not items:
            problems.append(f"{label!r} holds no item")
        elif not any(needle in item for item in items):
            problems.append(f"{label!r} has no item naming {needle!r}")
    flat = " ".join(text.split())
    for phrase in ("your responsibility", "not legal advice"):
        if phrase not in flat:
            problems.append(f"missing {phrase!r}")
    return problems


def test_lyrics_and_legal_says_what_is_known_and_what_is_not() -> None:
    assert licence_statement_problems(section("Lyrics and legal")) == []


def test_the_licence_statement_check_fails_on_a_missing_part() -> None:
    text = section("Lyrics and legal")
    assert licence_statement_problems(text) == []
    no_unknown = text.replace("What is not known", "Nothing more")
    assert licence_statement_problems(no_unknown) == ["no 'What is not known' part"]
    no_date = text.replace("What is known, checked", "What is known, as of")
    assert licence_statement_problems(no_date) == ["'What is known' has no check date"]
    no_items = re.sub(r"(?m)^- .*\n?", "", text)
    assert "'What is known' holds no item" in licence_statement_problems(no_items)
    assert "'What is not known' holds no item" in licence_statement_problems(no_items)
    assert "missing 'not legal advice'" in licence_statement_problems(
        text.replace("not legal advice", "fine")
    )


def test_the_license_section_and_the_footer() -> None:
    text = section("License")
    assert "MIT" in text and "[LICENSE](LICENSE)" in text
    assert blocks(readme())[-1] == ANY_SERVER
    assert readme().count(ANY_SERVER) == 1


# The Servers table, and every server claim held to it (CMP-03, D-31, D-32, D-36)

# The tested three, plus Plexamp, the Plex player the Plex test used.
TESTED = ("Plex", "Plexamp", "Jellyfin", "Navidrome")
UNTESTED = ("Emby", "Kodi", "Music Assistant", "Subsonic", "Airsonic", "Ampache", "Gonic")
TABLE_DATE = re.compile(r"\d{4}-\d{2}-\d{2}( to \d{4}-\d{2}-\d{2})?")
SERVER_ROWS = [
    "Plex",
    "Jellyfin",
    "Navidrome",
    "Emby",
    "Kodi",
    "Music Assistant",
    "Subsonic clients",
]
PLEX_LISTS_BOTH = "With both `.lrc` and `.txt`, Plex lists both"


def names_in(line: str, names: tuple[str, ...]) -> list[str]:
    """Names found in a line as whole words, case-sensitively, so Plexamp is not Plex."""
    return [name for name in names if re.search(rf"(?<!\w){re.escape(name)}(?!\w)", line)]


def server_claim_problems(lines: list[str]) -> list[str]:
    """Lines that name an untested server at all, or call a tested one untested (D-32)."""
    problems = []
    for line in lines:
        lowered = line.lower()
        if names_in(line, UNTESTED):
            problems.append(line)
        elif names_in(line, TESTED) and ("untested" in lowered or "not tested" in lowered):
            problems.append(line)
    return problems


def plex_txt_disagrees(plex_text: str, cell: str) -> bool:
    """Whether the Plex row's .txt cell and the Plex section give opposite answers (CMP-03)."""
    lists = PLEX_LISTS_BOTH in " ".join(plex_text.split())
    attached = cell.strip().startswith("attaches")
    return lists != attached


def server_rows(text: str) -> list[list[str]]:
    """The body rows of the first table in text, as lists of stripped cells."""
    rows = [line for line in text.splitlines() if line.startswith("|")]
    body = [row for row in rows[2:]]
    return [[cell.strip() for cell in row.strip().strip("|").split("|")] for row in body]


def readme_without_servers() -> list[str]:
    text = readme()
    return text.replace(section("Servers"), "\n").splitlines()


def site_lines() -> list[str]:
    found = []
    for path in sorted((ROOT / "site" / "src").rglob("*")):
        posix = path.as_posix()
        if path.suffix not in (".mdx", ".astro") or "content/docs/docs" in posix:
            continue
        found += path.read_text(encoding="utf-8").splitlines()
    return found


def test_the_servers_table_lists_the_tested_and_the_untested() -> None:
    servers = section("Servers")
    rows = server_rows(servers)
    assert [row[0] for row in rows] == SERVER_ROWS
    assert all(len(row) == 7 for row in rows)
    versions = ["PMS 1.43.4.10903, with Plex Pass", "12.4.0", "0.65.0"]
    dates = ["2026-11-10 to 2026-11-11", "2026-12-14", "2026-12-14"]
    for row, version, date in zip(rows[:3], versions, dates, strict=True):
        assert row[1] == version
        assert row[2] == date
        assert TABLE_DATE.fullmatch(row[2])
        assert row[-1] == "tested"
    plex = rows[0]
    assert plex[4] == "attaches; display not tested"
    assert not plex_txt_disagrees(section("Plex"), plex[4])
    for row in rows[3:]:
        assert row[1:3] == ["-", "-"]
        assert row[3:6] == ["not tested"] * 3
        assert row[-1] == "untested"


def test_the_servers_table_parser_finds_nothing_in_a_section_without_a_table() -> None:
    assert server_rows("## Servers\n\nNo table here.\n") == []


def test_the_plex_txt_check_flags_a_disagreement() -> None:
    plex = section("Plex")
    assert plex_txt_disagrees(plex, "not tested")
    assert plex_txt_disagrees("Plex shows the .lrc.", "attaches; display not tested")
    assert not plex_txt_disagrees(plex, "attaches; display not tested")


def test_the_date_rule_takes_a_day_or_a_range_and_nothing_else() -> None:
    for good in ("2026-12-14", "2026-11-10 to 2026-11-11"):
        assert TABLE_DATE.fullmatch(good), good
    for bad in ("2026-11-10 and 2026-11-11", "-", "2026-11"):
        assert not TABLE_DATE.fullmatch(bad), bad


def test_every_server_named_outside_the_table_is_tested() -> None:
    assert server_claim_problems(readme_without_servers()) == []
    assert server_claim_problems(site_lines()) == []


def test_the_server_claim_check_flags_a_false_claim() -> None:
    planted = ["Emby shows plyrix's lyrics.", "Emby is untested.", "Navidrome: not tested yet."]
    assert server_claim_problems(planted) == planted
    assert server_claim_problems(["Plexamp scrolls them.", "Jellyfin 12.4.0 shows them."]) == []
    assert server_claim_problems(["Plexamp is not tested."]) == ["Plexamp is not tested."]
    assert server_claim_problems(["Subsonic clients differ."]) == ["Subsonic clients differ."]


def test_the_servers_section_states_what_is_not_known_about_plex() -> None:
    text = " ".join(section("Servers").split())
    assert "Plex Pass" in text
    assert "not known" in text
    assert "embedded" in text
    assert "network use" in text and "has not measured" in text


def test_the_any_server_line_names_only_tested_servers() -> None:
    assert server_claim_problems([ANY_SERVER]) == []


# The site's source is in the checker's scope (05-05)


def test_the_site_source_is_in_the_default_scope_and_passes() -> None:
    assert "site/src" in checker.DEFAULT_PATHS
    problems = checker.check(["site/src"])
    assert problems == [], "\n".join(str(p) for p in problems)


def test_a_planted_number_in_site_source_is_flagged(tmp_path: Path) -> None:
    page = tmp_path / "src" / "content" / "docs" / "planted.mdx"
    page.parent.mkdir(parents=True)
    page.write_text("---\ntitle: x\n---\n\nMatches 42.4% more.\n", encoding="utf-8")
    assert [p.rule for p in checker.check([tmp_path / "src"])] == ["number"]


def test_the_generated_docs_pages_are_not_checked_twice() -> None:
    # They are the README split up, and the README is already in scope.
    files = checker.files_under(ROOT / "site" / "src", html_mode=False)
    assert not [f for f in files if "content/docs/docs" in f.as_posix()]
