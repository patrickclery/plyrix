"""The lookup plan: which requests a track gets and in what order. Touches no file or ledger.

A run and `plyrix explain` both call `find`, so explain sends LRCLIB exactly what a run sends.
"""

import math
from collections.abc import Iterator
from dataclasses import dataclass

import requests

from plyrix import lrclib, matching
from plyrix.domain import TrackTags, lookup_artist
from plyrix.lrclib import Status

# The most rows /api/search returns (SEARCH_RESULT_LIMIT on the pinned rev), with no paging.
_SEARCH_PAGE = 20
PREFLIGHT_STOPS = {
    lrclib.Preflight.UNAVAILABLE: "LRCLIB is not answering at lrclib_url (PLYRIX_LRCLIB_URL)",
    lrclib.Preflight.INDEX_NOT_READY: "LRCLIB is unavailable or still rebuilding its search index",
    lrclib.Preflight.NO_TRACKS: "LRCLIB holds no tracks, so load a dump first",
}


@dataclass(frozen=True)
class Query:
    """What a track is looked up by. The album is stripped, and None when it is empty."""

    artist: str
    title: str
    album: str | None
    duration: float


@dataclass
class StepAnswer:
    """One request made, and what LRCLIB said to it."""

    search: bool
    artist: str
    title: str
    album: str | None
    status: Status
    rows: list[dict[str, object]]


@dataclass
class Found:
    """How a lookup went.

    `server_rejected` says the server refused a step and no row was seen, which is a miss for that
    reason. `searched` says a search was answered. `unavailable` says a step failed, so nothing
    here may be recorded as a miss.
    """

    verdict: matching.Verdict
    server_rejected: bool
    searched: bool
    unavailable: bool
    steps: list[StepAnswer]
    records: list[dict[str, object]]


def is_usable_duration(duration: float) -> bool:
    """Say whether a duration can be matched against."""
    return math.isfinite(duration) and duration > 0


def query_for(found: TrackTags) -> Query | None:
    """Return what to look a track up by, or None when its tags leave nothing to ask with."""
    artist = lookup_artist(found.artist, found.albumartist)
    title = (found.title or "").strip()
    duration = found.duration
    if artist is None or not title or duration is None or not is_usable_duration(duration):
        return None
    return Query(artist, title, (found.album or "").strip() or None, duration)


def find(
    session: requests.Session,
    base: str,
    query: Query,
    rejected: frozenset[int] = frozenset(),
) -> Found:
    """Find the best row for a track, asking LRCLIB each step of the plan in turn.

    Every row found so far is judged together after each step, stopping at a valid synced one. A
    failed step throws away what the others found, as the search might have held a synced row, and
    a miss recorded now would stay settled under a set dump id. A row whose id is in rejected never
    stops the plan, so the next step is still asked.
    """
    records: list[dict[str, object]] = []
    steps: list[StepAnswer] = []
    server_rejected = searched = False
    verdict = _judge(records, query, rejected)
    for answer in _answers(session, base, query):
        steps.append(answer)
        if answer.status is Status.UNAVAILABLE:
            return Found(verdict, False, searched, True, steps, records)
        server_rejected = server_rejected or answer.status is Status.REJECTED
        searched = searched or (answer.search and answer.status is Status.FOUND)
        records.extend(answer.rows)
        verdict = _judge(records, query, rejected)
        if verdict.synced is not None:
            break
    return Found(verdict, server_rejected and not records, searched, False, steps, records)


def _judge(
    records: list[dict[str, object]], query: Query, rejected: frozenset[int]
) -> matching.Verdict:
    return matching.judge(records, query.artist, query.title, query.album, query.duration, rejected)


def _answers(session: requests.Session, base: str, query: Query) -> Iterator[StepAnswer]:
    """Ask LRCLIB each step of the plan in turn, so a caller that stops also stops the requests."""
    for artist, title, album in matching.lookup_steps(query.artist, query.title, query.album):
        status, record = lrclib.get(session, base, artist, title, album, query.duration)
        yield StepAnswer(False, artist, title, album, status, [] if record is None else [record])
    search_artist, search_title = matching.search_form(query.artist, query.title)
    status, rows = lrclib.search(session, base, search_artist, search_title)
    yield StepAnswer(True, search_artist, search_title, None, status, rows or [])
    if query.album and rows is not None and len(rows) >= _SEARCH_PAGE:
        status, rows = lrclib.search(session, base, search_artist, search_title, query.album)
        yield StepAnswer(True, search_artist, search_title, query.album, status, rows or [])
