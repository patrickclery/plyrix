"""A read-only account of why a track did or did not get lyrics.

It writes nothing, and the CLI prints what it returns. Every value from a tag or from LRCLIB goes
through `domain.show`, so a control character in either reaches the terminal escaped.
"""

import os
from dataclasses import dataclass

from plyrix import lookup, lrclib, matching, removal, tags
from plyrix.config import Settings
from plyrix.domain import Kind, SidecarState, show
from plyrix.state import db

EXIT_LRCLIB_NOT_READY = 75


@dataclass
class Explained:
    """The lines to print, and the exit code that goes with them."""

    lines: list[str]
    code: int


_STATES = {
    SidecarState.ABSENT: "absent",
    SidecarState.OWNED: "plyrix's",
    SidecarState.EDITED: "edited",
    SidecarState.FOREIGN: "not plyrix's",
    SidecarState.NOT_A_FILE: "not a file",
}


def account(settings: Settings, path: bytes) -> Explained:
    """Say what a run would do with the audio file at path, from the same lookup plan a run uses.

    The ledger is a snapshot taken without waiting for a run, so a run in progress is never held up.
    Raises db.StateError when it can't be read.
    """
    conn = db.connect_snapshot(settings.state_db, no_wait=True)
    try:
        found = tags.read(path)
        lines = [
            f"tag artist {_value(found.artist)}",
            f"tag album_artist {_value(found.albumartist)}",
            f"tag title {_value(found.title)}",
            f"tag album {_value(found.album)}",
            f"tag duration {_value(found.duration)}",
        ]
        code = 0
        query = lookup.query_for(found)
        if query is None:
            lines.append("not looked up: untagged")
        else:
            asked, code = _ask_lrclib(settings, query)
            lines.extend(asked)
        lines.extend(_ledger_lines(conn, path))
        lines.extend(_sidecar_lines(conn, path))
    finally:
        conn.close()
    return Explained(lines, code)


def _ask_lrclib(settings: Settings, query: lookup.Query) -> tuple[list[str], int]:
    """Return what the lookup plan asked and answered, and the exit code that goes with it."""
    search_artist, search_title = matching.search_form(query.artist, query.title)
    lines = [f"search artist {_value(search_artist)} title {_value(search_title)}"]
    session = lrclib.new_session()
    base = str(settings.lrclib_url)
    readiness = lrclib.preflight(session, base)
    if readiness is not lrclib.Preflight.READY:
        lines.append(f"lookup could not run: {lookup.PREFLIGHT_STOPS[readiness]}")
        return lines, EXIT_LRCLIB_NOT_READY
    result = lookup.find(session, base, query)
    lines.extend(_step_line(number, step) for number, step in enumerate(result.steps, start=1))
    if result.unavailable:
        lines.append("lookup could not run: LRCLIB stopped answering")
        return lines, EXIT_LRCLIB_NOT_READY
    lines.append(_verdict_line(result.verdict))
    return lines, 0


def _ledger_lines(conn: db.Connection, path: bytes) -> list[str]:
    detail = db.track_detail(conn, path)
    if detail is None:
        return ["ledger none"]
    reason = None if detail.reason is None else detail.reason.value
    return [
        f"ledger outcome {detail.outcome.value} reason {_value(reason)} "
        f"dump_id {_value(detail.dump_id or None)} lrclib_id {_value(detail.lrclib_id)} "
        f"checked_at {_value(detail.checked_at)} matcher_version {detail.matcher_version}"
    ]


def _sidecar_lines(conn: db.Connection, path: bytes) -> list[str]:
    directory, name = os.path.split(path)
    stem = os.path.splitext(name)[0]
    lines = []
    for kind in (Kind.LRC, Kind.TXT):
        sidecar = stem + kind.value
        track = removal.sidecar_track(directory, sidecar, kind)
        if track is None:
            continue
        try:
            view = removal.sidecar_state(conn, track, kind)
        except OSError:
            lines.append(f"sidecar {show(sidecar)} can't be read")
            continue
        origin = "" if view.origin is None else f" origin {_value(view.origin)}"
        lines.append(f"sidecar {show(sidecar)} {_STATES[view.state]}{origin}")
    return lines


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
