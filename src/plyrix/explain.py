"""A read-only account of why a track did or did not get lyrics.

It writes nothing, and the CLI prints what it returns. Every value from a tag or from LRCLIB goes
through `domain.show`, so a control character in either reaches the terminal escaped.
"""

import os
import time
from dataclasses import dataclass

from plyrix import config, lookup, lrclib, matching, removal, tags, walker
from plyrix.config import Settings
from plyrix.domain import AUDIO_SUFFIXES, Kind, SidecarState, is_settling, show
from plyrix.state import db

EXIT_LRCLIB_NOT_READY = 75
NOT_A_TRACK = (
    "plyrix: the path to explain names no track, so give an audio file in the music root, "
    "or its .lrc or .txt"
)


class NotATrack(Exception):
    """PATH is inside the music root and names nothing a run would look at."""

    def __init__(self, message: str = NOT_A_TRACK) -> None:
        super().__init__(message)
        self.message = message


@dataclass
class Explained:
    """The lines to print, and the exit code that goes with them."""

    lines: list[str]
    code: int


def target(settings: Settings, given: bytes) -> bytes:
    """Return the audio file to explain for what the user named, or raise NotATrack.

    The folder is resolved, so `..` and links in it can't lead out of the music root, but the final
    name is kept as given, so a symlinked track is seen as a symlink and not followed. A .lrc or
    .txt name stands for the audio file of its stem. Two audio files of one stem are a stem
    collision, and the first in sorted order is returned so that account can say so.
    """
    if os.path.isdir(given):
        raise NotATrack
    name = os.path.basename(given)
    resolved, _ = config.contain(settings, [os.path.dirname(given) or b"."])
    if not name or not resolved:
        raise NotATrack
    folder = resolved[0]
    stem, suffix = os.path.splitext(name)
    suffix = suffix.lower()
    if suffix in AUDIO_SUFFIXES:
        path = os.path.join(folder, name)
        if not os.path.lexists(path):
            raise NotATrack
        return path
    if suffix not in (Kind.LRC.value, Kind.TXT.value):
        raise NotATrack
    try:
        with os.scandir(folder) as listing:
            names = sorted(entry.name for entry in listing)
    except OSError:
        raise NotATrack from None
    for candidate in names:
        found_stem, found_suffix = os.path.splitext(candidate)
        if found_stem == stem and found_suffix.lower() in AUDIO_SUFFIXES:
            return os.path.join(folder, candidate)
    raise NotATrack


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
        code = 0
        rejected = _rejected_ids(conn, path)
        lines = _skipped(settings, path)
        if not lines:
            lines, code = _read_and_ask(settings, path, rejected)
        lines.extend(_ledger_lines(conn, path))
        lines.extend(_sidecar_lines(conn, path))
    finally:
        conn.close()
    return Explained(lines, code)


def _rejected_ids(conn: db.Connection, path: bytes) -> frozenset[int]:
    """Return the LRCLIB ids the user rejected for this track, read from the ledger's copy."""
    return db.rejected_ids(conn, path)


def _skipped(settings: Settings, path: bytes) -> list[str]:
    """Say why a run would skip this file, by the walker's rules and order, or say nothing."""
    root = os.path.realpath(os.fsencode(settings.music_root))
    if walker.is_excluded(root, path, settings.excludes):
        return ["skipped excluded: a pattern in excludes (PLYRIX_EXCLUDES) matches this path"]
    if os.path.islink(path):
        return ["skipped symlink: a run never follows a symlinked track"]
    try:
        status = os.lstat(path)
    except OSError:
        return []
    # A FIFO or device named like audio would block the tag read, and a run never opens one. A
    # symlink was ruled out above, so isfile says what lstat would.
    if not os.path.isfile(path):
        return ["skipped unreadable: not a regular file"]
    if is_settling(status.st_mtime_ns, time.time_ns(), settings.watch_settle):
        return ["skipped settling: changed within watch_settle (PLYRIX_WATCH_SETTLE)"]
    if _shares_a_stem(root, settings, path):
        return ["skipped stem_collision: another audio file has the same name before its suffix"]
    return []


def _shares_a_stem(root: bytes, settings: Settings, path: bytes) -> bool:
    """Say whether another audio file a run would count sits beside this one with its stem."""
    directory, name = os.path.split(path)
    stem = os.path.splitext(name)[0]
    try:
        with os.scandir(directory) as listing:
            entries = sorted(listing, key=lambda entry: entry.name)
    except OSError:
        return False
    same = 0
    for entry in entries:
        found_stem, suffix = os.path.splitext(entry.name)
        if found_stem != stem or suffix.lower() not in AUDIO_SUFFIXES:
            continue
        if walker.is_excluded(root, entry.path, settings.excludes):
            continue
        try:
            if entry.is_file(follow_symlinks=False):
                same += 1
        except OSError:
            continue
    return same > 1


def _read_and_ask(
    settings: Settings, path: bytes, rejected: frozenset[int]
) -> tuple[list[str], int]:
    """Return the tags read and what the lookup plan asked and answered, with the exit code."""
    try:
        found = tags.read(path)
    except (tags.Unreadable, tags.Gone):
        return ["tags unreadable"], 0
    except tags.AccessFailed:
        return ["tags read_failed"], 0
    lines = [
        f"tag artist {_value(found.artist)}",
        f"tag album_artist {_value(found.albumartist)}",
        f"tag title {_value(found.title)}",
        f"tag album {_value(found.album)}",
        f"tag duration {_value(found.duration)}",
    ]
    query = lookup.query_for(found)
    if query is None:
        return [*lines, "not looked up: untagged"], 0
    asked, code = _ask_lrclib(settings, query, rejected)
    return [*lines, *asked], code


def _ask_lrclib(
    settings: Settings, query: lookup.Query, rejected: frozenset[int]
) -> tuple[list[str], int]:
    """Return what the lookup plan asked and answered, and the exit code that goes with it.

    The candidate lines and the verdict line weigh the one rejected set the plan was given.
    """
    search_artist, search_title = matching.search_form(query.artist, query.title)
    lines = [f"search artist {_value(search_artist)} title {_value(search_title)}"]
    session = lrclib.new_session()
    base = str(settings.lrclib_url)
    readiness = lrclib.preflight(session, base)
    if readiness is not lrclib.Preflight.READY:
        lines.append(f"lookup could not run: {lookup.PREFLIGHT_STOPS[readiness]}")
        return lines, EXIT_LRCLIB_NOT_READY
    result = lookup.find(session, base, query, rejected)
    lines.extend(_step_line(number, step) for number, step in enumerate(result.steps, start=1))
    if result.unavailable:
        lines.append("lookup could not run: LRCLIB stopped answering")
        return lines, EXIT_LRCLIB_NOT_READY
    lines.extend(_candidate_lines(result.records, query, rejected))
    lines.append(_rejected_line(rejected))
    lines.append(_verdict_line(result.verdict, query.title))
    return lines, 0


def _ledger_lines(conn: db.Connection, path: bytes) -> list[str]:
    detail = db.track_detail(conn, path)
    if detail is None:
        return ["ledger none"]
    reason = None if detail.reason is None else detail.reason.value
    return [
        f"ledger outcome {detail.outcome.value} reason {_value(reason)} "
        f"dump_id {_value(detail.dump_id or None)} lrclib_id {_value(detail.lrclib_id)} "
        f"checked_at {_value(detail.checked_at)} matcher_version {detail.matcher_version} "
        f"title_fallback {_yes_no(detail.title_fallback)}"
    ]


def _yes_no(flag: bool | None) -> str:
    return "-" if flag is None else "yes" if flag else "no"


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


def _candidate_lines(
    records: list[dict[str, object]], query: lookup.Query, rejected: frozenset[int]
) -> list[str]:
    """One line per distinct row id, at its first sighting, in the order LRCLIB returned them."""
    lines = []
    seen: set[int] = set()
    for found in matching.assess(
        records, query.artist, query.title, query.album, query.duration, rejected
    ):
        candidate = found.candidate
        if candidate.id is not None:
            if candidate.id in seen:
                continue
            seen.add(candidate.id)
        duration = None if candidate.duration is None else f"{candidate.duration:.1f}"
        line = (
            f"candidate {_value(candidate.id)} artist {_value(candidate.artist)} "
            f"title {_value(candidate.title)} album {_value(candidate.album)} "
            f"duration {_value(duration)} synced {_line_count(candidate.synced)} "
            f"plain {_line_count(candidate.plain)} "
            f"instrumental {'yes' if candidate.instrumental else 'no'} "
            f"{'accepted' if found.miss is None else found.miss.value}"
        )
        if found.timing_ok is not None:
            line += f" timing {'ok' if found.timing_ok else 'failed'}"
        lines.append(line)
    return lines


def _line_count(text: str | None) -> str:
    """Say how many lines a lyric text has, never the text itself."""
    if text is None:
        return "none"
    return f"{sum(1 for line in text.splitlines() if line.strip())} lines"


def _rejected_line(rejected: frozenset[int]) -> str:
    return "rejected " + (", ".join(str(found) for found in sorted(rejected)) or "none")


def _verdict_line(verdict: matching.Verdict, title: str) -> str:
    """Say what the lookup chose, and whether that row's title differs from the track's (D-28)."""
    if verdict.synced is not None:
        kind, chosen = "synced", verdict.synced
    elif verdict.plain:
        kind, chosen = "plain", verdict.plain[0]
    elif verdict.instrumental is not None:
        kind, chosen = "instrumental", verdict.instrumental
    else:
        return f"verdict no_match {verdict.miss.value} {_value(verdict.miss_id)}"
    fallback = _yes_no(matching.title_fallback(chosen, title))
    return f"verdict {kind} {_value(chosen.id)} fallback {fallback}"


def _value(value: object) -> str:
    """Return a tag or LRCLIB value as printable ASCII, or - when there is none."""
    if value is None:
        return "-"
    return show(str(value).encode("utf-8", "surrogatepass"))
