"""A read-only account of why a track did or did not get lyrics.

It writes nothing, and the CLI prints what it returns. Every value from a tag or from LRCLIB goes
through `domain.show`, so a control character in either reaches the terminal escaped.
"""

from dataclasses import dataclass

from plyrix import lookup, lrclib, matching, tags
from plyrix.config import Settings
from plyrix.domain import show

EXIT_LRCLIB_NOT_READY = 75


@dataclass
class Explained:
    """The lines to print, and the exit code that goes with them."""

    lines: list[str]
    code: int


def account(settings: Settings, path: bytes) -> Explained:
    """Say what a run would do with the audio file at path, from the same lookup plan a run uses."""
    found = tags.read(path)
    lines = [
        f"tag artist {_value(found.artist)}",
        f"tag album_artist {_value(found.albumartist)}",
        f"tag title {_value(found.title)}",
        f"tag album {_value(found.album)}",
        f"tag duration {_value(found.duration)}",
    ]
    query = lookup.query_for(found)
    if query is None:
        return Explained([*lines, "not looked up: untagged"], 0)
    search_artist, search_title = matching.search_form(query.artist, query.title)
    lines.append(f"search artist {_value(search_artist)} title {_value(search_title)}")

    session = lrclib.new_session()
    base = str(settings.lrclib_url)
    readiness = lrclib.preflight(session, base)
    if readiness is not lrclib.Preflight.READY:
        stop = f"lookup could not run: {lookup.PREFLIGHT_STOPS[readiness]}"
        return Explained([*lines, stop], EXIT_LRCLIB_NOT_READY)
    result = lookup.find(session, base, query)
    lines.extend(_step_line(number, step) for number, step in enumerate(result.steps, start=1))
    if result.unavailable:
        stop = "lookup could not run: LRCLIB stopped answering"
        return Explained([*lines, stop], EXIT_LRCLIB_NOT_READY)
    lines.append(_verdict_line(result.verdict))
    return Explained(lines, 0)


def _step_line(number: int, step: lookup.StepAnswer) -> str:
    kind = "search" if step.search else "get"
    return (
        f"step {number} {kind} {step.status.name.lower()} artist {_value(step.artist)} "
        f"title {_value(step.title)} album {_value(step.album)} rows {len(step.rows)}"
    )


def _verdict_line(verdict: matching.Verdict) -> str:
    if verdict.synced is not None:
        return f"verdict synced {_value(verdict.synced.id)}"
    if verdict.plain:
        return f"verdict plain {_value(verdict.plain[0].id)}"
    if verdict.instrumental is not None:
        return f"verdict instrumental {_value(verdict.instrumental.id)}"
    return f"verdict no_match {verdict.miss.value} {_value(verdict.miss_id)}"


def _value(value: object) -> str:
    """Return a tag or LRCLIB value as printable ASCII, or - when there is none."""
    if value is None:
        return "-"
    return show(str(value).encode("utf-8", "surrogatepass"))
