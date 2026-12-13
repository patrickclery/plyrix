"""The watcher's health file: what it holds and how a reader judges it.

Nothing here reads or writes a file or the clock: the watcher writes the payload, `plyrix health`
reads the bytes and asks for a verdict at a time it passes in. The file holds times, counts and a
mode, and never a path, a tag or lyric text, so the line a verdict gives can go in any log.
"""

import json
import math
from collections.abc import Mapping
from dataclasses import dataclass

VERSION = 1
# A reader refuses more than this, as the state folder may be shared and the file replaced.
MAX_BYTES = 64 * 1024
# Under 2 minutes is healthy (CONTEXT [Health]): four missed 30-second heartbeats.
STALE_SECONDS = 120.0
MODES = ("inotify", "poll", "degraded")
BREAKERS = ("closed", "open")

NO_FILE = "unhealthy (no readable health file; is plyrix watch running?)"


@dataclass(frozen=True)
class Drain:
    """The last drain the watcher ran, as the exit code and counts it printed."""

    at: float
    exit: int
    drained: int
    written: int
    waiting: int


@dataclass(frozen=True)
class Retry:
    """The last Plex refresh retry: its time, exit code and the albums Plex still did not list."""

    at: float
    exit: int
    not_in_plex: int


@dataclass(frozen=True)
class Audit:
    """The last audit of folder times: its start, and the changed folders no event reached."""

    at: float
    missed: int


@dataclass(frozen=True)
class Snapshot:
    """What the watcher knew when it last wrote the file. Times are wall-clock epoch seconds."""

    heartbeat: float
    started_at: float
    mode: str
    stopped: bool = False
    last_event: float | None = None
    queue_depth: int = 0
    oldest_entry_age: float | None = None
    last_drain: Drain | None = None
    watch_missed: int = 0
    covered_until: float | None = None
    caught_up: bool = True
    # "open" while a storm of changed folders has the watcher pausing per-folder queuing.
    breaker: str = "closed"
    last_audit: Audit | None = None
    last_retry: Retry | None = None


def payload(snapshot: Snapshot) -> dict[str, object]:
    """Return the snapshot as the JSON object the watcher writes."""
    drain = snapshot.last_drain
    audit = snapshot.last_audit
    retry = snapshot.last_retry
    return {
        "health_version": VERSION,
        "heartbeat": snapshot.heartbeat,
        "started_at": snapshot.started_at,
        "mode": snapshot.mode,
        "stopped": snapshot.stopped,
        "last_event": snapshot.last_event,
        "queue_depth": snapshot.queue_depth,
        "oldest_entry_age": snapshot.oldest_entry_age,
        "last_drain": (
            None
            if drain is None
            else {
                "at": drain.at,
                "exit": drain.exit,
                "drained": drain.drained,
                "written": drain.written,
                "waiting": drain.waiting,
            }
        ),
        "watch_missed": snapshot.watch_missed,
        "covered_until": snapshot.covered_until,
        "caught_up": snapshot.caught_up,
        "breaker": snapshot.breaker,
        "last_audit": (None if audit is None else {"at": audit.at, "missed": audit.missed}),
        "last_retry": (
            None
            if retry is None
            else {"at": retry.at, "exit": retry.exit, "not_in_plex": retry.not_in_plex}
        ),
    }


class _Untrusted(Exception):
    """A field that isn't what the format says."""


def _refuse_constant(name: str) -> object:
    raise ValueError(name)


def parse(data: bytes) -> Snapshot | None:
    """Return the snapshot the bytes hold, or None for anything not to be trusted.

    The file may be written by another uid, so every field is checked for its type. Unknown keys
    are ignored and optional ones may be absent or null.
    """
    try:
        loaded = json.loads(data.decode("utf-8"), parse_constant=_refuse_constant)
        return _snapshot(loaded)
    except (ValueError, _Untrusted, OverflowError, RecursionError):
        return None


def _snapshot(loaded: object) -> Snapshot:
    if not isinstance(loaded, dict):
        raise _Untrusted
    version = loaded.get("health_version")
    if type(version) is not int or version != VERSION:
        raise _Untrusted
    mode = loaded.get("mode")
    if not isinstance(mode, str) or mode not in MODES:
        raise _Untrusted
    stopped = loaded.get("stopped", False)
    if stopped is None:
        stopped = False
    if not isinstance(stopped, bool):
        raise _Untrusted
    caught_up = loaded.get("caught_up", True)
    if caught_up is None:
        caught_up = True
    if not isinstance(caught_up, bool):
        raise _Untrusted
    breaker = loaded.get("breaker", "closed")
    if breaker is None:
        breaker = "closed"
    if not isinstance(breaker, str) or breaker not in BREAKERS:
        raise _Untrusted
    drain = loaded.get("last_drain")
    audit = loaded.get("last_audit")
    retry = loaded.get("last_retry")
    return Snapshot(
        heartbeat=_time(loaded, "heartbeat"),
        started_at=_time(loaded, "started_at"),
        mode=mode,
        stopped=stopped,
        last_event=_optional_time(loaded, "last_event"),
        queue_depth=_count(loaded, "queue_depth"),
        oldest_entry_age=_optional_time(loaded, "oldest_entry_age"),
        last_drain=None if drain is None else _drain(drain),
        watch_missed=_count(loaded, "watch_missed"),
        covered_until=_optional_time(loaded, "covered_until"),
        caught_up=caught_up,
        breaker=breaker,
        last_audit=None if audit is None else _audit(audit),
        last_retry=None if retry is None else _retry(retry),
    )


def _retry(loaded: object) -> Retry:
    if not isinstance(loaded, dict):
        raise _Untrusted
    return Retry(
        at=_time(loaded, "at"),
        exit=_whole(loaded, "exit"),
        not_in_plex=_count(loaded, "not_in_plex", required=True),
    )


def _audit(loaded: object) -> Audit:
    if not isinstance(loaded, dict):
        raise _Untrusted
    return Audit(at=_time(loaded, "at"), missed=_count(loaded, "missed", required=True))


def _drain(loaded: object) -> Drain:
    if not isinstance(loaded, dict):
        raise _Untrusted
    return Drain(
        at=_time(loaded, "at"),
        exit=_whole(loaded, "exit"),
        drained=_count(loaded, "drained", required=True),
        written=_count(loaded, "written", required=True),
        waiting=_count(loaded, "waiting", required=True),
    )


def _number(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise _Untrusted
    try:
        number = float(value)
    except OverflowError:
        raise _Untrusted from None
    if not math.isfinite(number):
        raise _Untrusted
    return number


def _time(fields: Mapping[str, object], name: str) -> float:
    if name not in fields:
        raise _Untrusted
    return _number(fields[name])


def _optional_time(fields: Mapping[str, object], name: str) -> float | None:
    value = fields.get(name)
    return None if value is None else _number(value)


def _whole(fields: Mapping[str, object], name: str) -> int:
    value = fields.get(name)
    if type(value) is not int:
        raise _Untrusted
    return value


def _count(fields: Mapping[str, object], name: str, *, required: bool = False) -> int:
    if not required and fields.get(name) is None:
        return 0
    value = _whole(fields, name)
    if value < 0:
        raise _Untrusted
    return value


def judge(snapshot: Snapshot | None, now: float) -> tuple[bool, str]:
    """Return whether the watcher is healthy at now, and the one line that says so.

    A heartbeat in the future, from a clock set back, counts as fresh. The age prints truncated,
    so a healthy line never shows the stale boundary. An ok line ends "(catching up)" while the
    watcher has a scan for what changed while it was deaf still to finish. In inotify mode, a last
    audit that found folders no event reached is unhealthy; poll and degraded modes scan anyway,
    so they ignore it.
    """
    if snapshot is None:
        return False, NO_FILE
    age = max(0.0, now - snapshot.heartbeat)
    fields = (
        f"mode={snapshot.mode} heartbeat={int(age)}s "
        f"queue={snapshot.queue_depth} watch_missed={snapshot.watch_missed}"
    )
    if snapshot.stopped:
        return False, f"unhealthy {fields} (the watcher stopped)"
    if age >= STALE_SECONDS:
        return False, f"unhealthy {fields} (heartbeat is stale)"
    audit = snapshot.last_audit
    if snapshot.mode == "inotify" and audit is not None and audit.missed > 0:
        return False, (
            f"unhealthy {fields} (the last audit found changed folders the watch missed: "
            f"{audit.missed}; set watch_mode (PLYRIX_WATCH_MODE) to poll if this repeats)"
        )
    if not snapshot.caught_up:
        return True, f"ok {fields} (catching up)"
    return True, f"ok {fields}"
